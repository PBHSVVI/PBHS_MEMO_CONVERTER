"""Isolated five-item qualification of mathematical authoring."""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import time
from datetime import UTC, datetime

from acceptance.phase108.comparison import comparison
from acceptance.phase108.evidence import publish

from .ai_router import ProviderError
from .canonical import build_canonical_memo
from .openai_adapter import primary_request_ceiling
from .openai_credit import BUCKET
from .phase103_replay import _count_corrections, _offline_semantic
from .phase107_experiment import BASELINE, CONTROL, REPRESENTATIVES, _provider
from .primary_guideline import fingerprint, packed, source_packet
from .rolling_credit import Phase107CreditRPC, historical_inventory
from .semantic import interpret_semantics
from .simple_guideline import AUTHOR, MAX_GUIDELINE_BYTES, MODERATOR, VERIFY, VERSION, evaluate, guideline_schema, project, review_schema


ORDER = ("1.2", "2.1", "4.1.2", "5.2.2", "5.2.5")
PRIOR_COMMITMENT = 11_325_400
MAXIMUM_COMMITMENT = 238_674_600
SCHEMAS = {"primary": guideline_schema(), "moderation": review_schema(), "verification": review_schema(correction=False)}


def _items(memo):
    def descend(items):
        for row in items:
            yield row
            yield from descend(row["children"])
    return {str(item["number"]): item for q in memo["questions"] for item in descend(q["items"])}


def _tasks(structure, normalized, visual, crops, job, source_hash, reference, *, rechecking=False):
    examples = [] if rechecking else json.loads(base64.b64decode(os.environ["MEMO_PHASE108_GOLD_EXAMPLES"], validate=True))
    if not rechecking and (len(examples) < 3 or len(packed(examples).encode()) > 12_000):
        raise ValueError("Approved private GOLD examples are missing or exceed the qualified envelope")
    prior_items = _items(reference)
    tasks = {}
    for question in structure["questions"]:
        qid = str(question["question_id"])
        if qid not in REPRESENTATIVES:
            continue
        if qid in tasks:
            raise ValueError("The representative question occurrence is ambiguous")
        crop = crops[question["source_region_asset"]]
        packet, _, asset = source_packet(question, structure, normalized, visual, crop)
        # Preserve preceding evidence. The new author reads the current item from the pixels.
        packet.pop("recognition_hints")
        for preceding in packet["prior_family_context"]:
            earlier = prior_items.get(str(preceding["question"]))
            if earlier and earlier["marks"]["status"] == "match" and earlier["marks"]["computed"]:
                preceding["verified_preceding_working"] = [
                    b["math"]["canonical_latex"] for a in earlier["alternatives"] for b in a["blocks"] if b["type"] == "math"
                ][:8]
        note = f"Source and preceding evidence\n{packed(packet)}"
        prompts = {
            "primary": f"{AUTHOR}\n\n{note}\n\nApproved editorial reference excerpts\n{packed(examples)}",
            "moderation": f"{MODERATOR}\n\n{note}\n\nProposed guideline\n",
            "verification": f"{VERIFY}\n\n{note}\n\nRevised guideline\n",
        }
        limits = {
            stage: primary_request_ceiling(stage, prompt, SCHEMAS[stage], crop,
                                           extra_bytes=MAX_GUIDELINE_BYTES if stage != "primary" else 0)
            for stage, prompt in prompts.items()
        }
        key = fingerprint([VERSION, job, source_hash, qid, packet["page"], packet["crop_sha256"]])
        tasks[qid] = (question, packet, None, asset, crop, key, prompts, None, limits)
    if set(tasks) != REPRESENTATIVES:
        raise ValueError("The representative scope is incomplete")
    return tasks


def run(db, trial, job, source, ingestion, normalized, structure, visual, crops, progress, *, paid, saved_run=None):
    prior = f"{trial.owner_id}/phase106-comparisons/{BASELINE}"
    baseline = db.download_json(BUCKET, f"{prior}/verification.json")
    reference = db.download_json(BUCKET, f"{prior}/canonical.json")
    history = historical_inventory(db)
    verified = {item["question_id"] for item in baseline["items"].values() if item["accepted"]}
    if (reference["audit"]["job_id"] != job["id"] or reference["source"]["files"][0]["sha256"] != trial.source_sha256
            or reference["totals"]["computed"] != 39 or len(verified) != 18 or verified & REPRESENTATIVES != {CONTROL}
            or history["history_digest"] != "66650d10e5733995c18cfbcf1c4b579ab12a3a2675e591e3d175388531452743"):
        raise ValueError("Saved mathematical or financial baseline differs from the approved trial")
    tasks = _tasks(structure, normalized, visual, crops, job["id"], trial.source_sha256, reference,
                   rechecking=saved_run is not None)
    scope = {tasks[qid][5]: tasks[qid][-1] for qid in ORDER}
    amount = sum(sum(limits.values()) for limits in scope.values())
    plan = {
        "maximum_requests": 3 * len(scope), "combined_cap_nusd": amount, "account_scope": scope,
        "questions": {qid: {"page": tasks[qid][1]["page"], "printed_marks": tasks[qid][1]["allocation"],
                            "limits": tasks[qid][-1]} for qid in ORDER},
        "active": trial.not_before <= datetime.now(UTC) <= trial.expires_at,
    }
    rpc = None
    holds = {}
    if saved_run is None:
        if not plan["active"] or not 0 < amount <= MAXIMUM_COMMITMENT:
            raise ValueError("The authoring request envelope is outside the approved trial")
        progress("phase108_plan", plan)
        if not paid:
            return {**plan, "new_inference_calls": 0}
        trial.require_source(db, job, trial.source_sha256, now=datetime.now(UTC))
        rpc = Phase107CreditRPC(db, os.environ["MEMO_PHASE107_WORKER_TOKEN"])
        balance = rpc.balance()
        if (balance["history_digest"] != history["history_digest"] or balance["phase107_commitment_nusd"] != PRIOR_COMMITMENT
                or balance["uncertain_nusd"] or balance["outstanding_nusd"]
                or amount > min(balance["phase107_remaining_nusd"], balance["pilot_remaining_nusd"])):
            raise ValueError("The approved rolling balance has changed")
    else:
        if paid or not re.fullmatch(r"\d{1,20}", saved_run):
            raise ValueError("The private recheck requires a saved, inference-free run")
        holds = json.loads(os.environ["MEMO_PHASE108_SOURCE_REVIEW_HOLDS"])
        if not set(holds) <= REPRESENTATIVES or set(holds.values()) - {"source_transcription_discrepancy_in_notes"}:
            raise ValueError("Saved source review holds are outside the representative scope")
    if os.environ["GITHUB_RUN_ATTEMPT"] != "1" or not re.fullmatch(r"\d+", os.environ["GITHUB_RUN_ID"]):
        raise ValueError("Only the original approved workflow can execute the experiment")

    output = f"{trial.owner_id}/phase108-comparisons/{os.environ['GITHUB_RUN_ID']}"
    projections = {}
    rows = {}
    interrupted = False
    deadline = time.monotonic() + 40 * 60
    for qid in ORDER:
        task = tasks[qid]
        question, packet, _, _, crop, key, prompts, _, _ = task
        retained = {}

        def ask(stage, revision=None):
            def financial_receipt(value):
                path = f"{output}/{key}-{stage}-credit.json"
                db.upload_json(BUCKET, path, value, upsert=False)
                if db.download_json(BUCKET, path) != value:
                    raise ValueError("The durable financial receipt differs from the worker copy")

            prompt = prompts[stage] + (packed(revision) if revision is not None else "")
            value, receipt = _provider(stage, prompt, SCHEMAS[stage], task, trial, job["id"], deadline, rpc,
                                       financial_receipt)
            retained[stage] = value
            db.upload_json(BUCKET, f"{output}/{key}-{stage}.json",
                           {"question": qid, "response": value, "provider": receipt}, upsert=False)
            progress("phase108_usage", {"question": qid, "stage": stage, "usage": receipt["usage"]})
            return value

        if saved_run is not None:
            saved_prefix = f"{trial.owner_id}/phase108-comparisons/{saved_run}/{key}"
            original = db.download_json(BUCKET, f"{saved_prefix}-primary.json")
            moderated = db.download_json(BUCKET, f"{saved_prefix}-moderation.json")
            if original["question"] != qid or moderated["question"] != qid:
                raise ValueError("Saved response question identity differs")
            result = evaluate(original["response"], lambda _: moderated["response"], lambda _: None, packet)
            if qid in holds:
                result["guideline"] = None
                result["issues"].append(holds[qid])
        elif interrupted:
            result = {"primary": None, "moderation": None, "verification": None, "guideline": None,
                      "issues": ["not_called_after_provider_failure"]}
        else:
            try:
                result = evaluate(ask("primary"), lambda draft: ask("moderation", draft),
                                  lambda draft: ask("verification", draft), packet)
            except ProviderError as error:
                result = {**dict.fromkeys(("primary", "moderation", "verification", "guideline")),
                          **retained, "issues": [error.code]}
                interrupted = True
        if result["guideline"]:
            try:
                projections[qid] = project(question, packet, result["guideline"], result)
            except ValueError:
                result["guideline"] = None
                result["issues"].append("canonical_source_projection_rejected")
        rows[qid] = {**result, "printed_marks": packet["allocation"], "page": packet["page"], "crop_sha256": packet["crop_sha256"]}

    experimental = copy.deepcopy(structure)
    experimental["questions"] = [projections.get(str(q["question_id"]), q) for q in experimental["questions"]]
    for qid, question in projections.items():
        asset_path = question["source_region_asset"]
        experimental["exceptions"] = [e for e in experimental["exceptions"] if not (
            e.get("affected_id") == qid and e.get("category") in {"visual_evidence_uncertain", "visual_math_notation_uncertain"}
            and e.get("suggestions") and all(s.get("rendered_asset_ref") == asset_path for s in e["suggestions"])
        )]
    semantic = interpret_semantics(experimental, classifier=_offline_semantic)
    canonical, validation, _ = build_canonical_memo(job, ingestion, normalized, experimental, semantic, source)
    db.upload_json(BUCKET, f"{output}/canonical.json", canonical, upsert=False)
    db.upload_json(BUCKET, f"{output}/validation.json", validation, upsert=False)
    items = _items(canonical)
    for qid in projections:
        item = items.get(qid, {})
        if (item.get("marks", {}).get("computed") != rows[qid]["printed_marks"] or item["marks"]["status"] != "match"
                or any(a["marks_computed"] != rows[qid]["printed_marks"] for a in item.get("alternatives", []))
                or any(issue["level"] == "red" and issue.get("affected_id") in {qid, item.get("item_id")}
                       for issue in validation["issues"])):
            rows[qid]["guideline"] = None
            rows[qid]["issues"].append("canonical_mark_allocation_did_not_match")
    admitted = {qid for qid, result in rows.items() if result["guideline"]}
    totals = {"verified_items": len(verified | admitted),
              "verified_marks": reference["totals"]["computed"] + sum(rows[qid]["printed_marks"] for qid in admitted - verified)}
    summary = {qid: {"admitted": qid in admitted, "issues": row["issues"],
                     "moderation": (row["moderation"] or {}).get("decision"),
                     "verification": (row["verification"] or {}).get("decision")}
               for qid, row in rows.items()}
    source_images = {qid: tasks[qid][4] for qid in ORDER}
    files = {f"source/Q{qid}.png": data for qid, data in source_images.items()}
    files["mathematical-comparison.json"] = packed(rows)
    report = {"outcomes": summary, "cumulative": totals, "regression_control_passed": CONTROL in admitted,
              "transactional_credit": rpc.balance() if rpc else None, "saved_recheck_of": saved_run,
              "live_job_unchanged": db.get_job(job["id"]) == job and not _count_corrections(db, job["id"])}
    progress("phase108_mathematical_result", report)
    try:
        rendered, render_summary = comparison(rows, source_images, rechecked=saved_run is not None)
        files.update(rendered)
        report["render"] = render_summary
    except Exception as error:
        report["render_error"] = getattr(error, "code", type(error).__name__)
    files["qualification-summary.json"] = packed(report)
    report["private_archive_sha256"] = publish(db, output, "phase108-comparison.json", files)
    if not report["live_job_unchanged"]:
        raise ValueError("The live job changed during the private comparison")
    return report
