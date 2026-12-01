"""Complete the existing Form 3 source replay in an isolated private workspace."""

from __future__ import annotations

import base64
import copy
import json
import os
import re
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from acceptance.phase108.evidence import publish

from .ai_router import ProviderError
from .canonical import _exception_record, build_canonical_memo, validate_canonical
from .openai_adapter import primary_request_ceiling
from .openai_credit import BUCKET
from .phase103_replay import _count_corrections, _offline_semantic
from .phase107_experiment import BASELINE, _provider
from .phase108_experiment import SCHEMAS, _items
from .primary_guideline import fingerprint, packed, source_packet
from .renderer import render_outputs
from .rolling_credit import Phase107CreditRPC, historical_inventory
from .semantic import build_semantic_plan, interpret_semantics
from .simple_guideline import AUTHOR, MAX_GUIDELINE_BYTES, MODERATOR, VERIFY, compile_guideline, evaluate, project


VERSION = "source-faithful-form3-replay-v1"
SOURCE_POLICY = """You are converting an existing memorandum. Preserve its mathematics, methods,
marks and annotation scope. Match each tick to the operation or result the teacher actually
marked. Independently check arithmetic and transcription using the source pixels and related
working. Do not assess curriculum, cognitive levels, suitability or difficulty. Do not add a
condition that the original mark does not require. Use short descriptors such as 'factors',
'substitution', 'signs', or 'coordinates'. For CA preserve the actual follow-through without
requiring the printed model answer. State only necessary marking conditions. Put applicable
source advisory notes in source_notes and review commentary solely in explanation. A listed
source figure will be included separately from the editable working. Preserve its role and
only assert numbers or labels that are visible or unambiguous from the working."""


def _private_env(name):
    return json.loads(base64.b64decode(os.environ[name], validate=True))


def _tasks(structure, normalized, visual, crops, job, source_sha, reference, examples):
    prior = _items(reference)
    tasks = {}
    for question in structure["questions"]:
        qid = str(question["question_id"])
        if not question.get("printed_marks"):
            continue
        if qid in tasks:
            raise ValueError("A scored source occurrence is ambiguous")
        crop = crops[question["source_region_asset"]]
        packet, figures, asset = source_packet(question, structure, normalized, visual, crop)
        packet.pop("recognition_hints")
        for preceding in packet["prior_family_context"]:
            saved = prior.get(str(preceding["question"]))
            if saved and saved["marks"]["status"] == "match":
                preceding["verified_preceding_working"] = [
                    block["math"]["canonical_latex"] for route in saved["alternatives"]
                    for block in route["blocks"] if block["type"] == "math"
                ][:8]
        note = f"Question crop binding and preceding source context\n{packed(packet)}"
        prompts = {
            "primary": f"{SOURCE_POLICY}\n\n{AUTHOR}\n\n{note}\n\nApproved examples of presentation\n{packed(examples)}",
            "moderation": f"{SOURCE_POLICY}\n\n{MODERATOR}\n\n{note}\n\nProposed guideline\n",
            "verification": f"{SOURCE_POLICY}\n\n{VERIFY}\n\n{note}\n\nRevised guideline\n",
        }
        limits = {
            stage: primary_request_ceiling(stage, prompt, SCHEMAS[stage], crop,
                                           extra_bytes=MAX_GUIDELINE_BYTES if stage != "primary" else 0)
            for stage, prompt in prompts.items()
        }
        key = fingerprint([VERSION, job, source_sha, qid, packet["page"], packet["crop_sha256"]])
        tasks[qid] = (question, packet, figures, asset, crop, key, prompts, None, limits)
    return tasks


def _source_review(review, tasks, source_sha):
    if review["source_sha256"] != source_sha:
        raise ValueError("Reviewed content must bind to the exact source")
    rows = {}
    for qid, reading in review["items"].items():
        _, packet, _, _, _, _, _, _, _ = tasks[qid]
        if reading["crop_sha256"] != packet["crop_sha256"] or not reading["source_review"].strip():
            raise ValueError("Reviewed content must bind to an independently checked crop")
        guideline, issues = compile_guideline(reading["guideline"], packet)
        rows[qid] = {"guideline": guideline, "issues": issues,
                     "moderation": {"decision": "independent_source_review", "explanation": reading["source_review"]}}
        if reading.get("prior_item_digest"):
            rows[qid]["prior_item_digest"] = reading["prior_item_digest"]
    return rows


def _candidate(expected, item, validation, qid):
    return (item and not item["children"] and item["marks"] == {
        "observed": expected, "computed": expected, "status": "match",
    } and bool(item["alternatives"]) and all(
        route["marks_computed"] == expected for route in item["alternatives"]
    ) and not any(issue["level"] == "red" and issue.get("affected_id") in {qid, item["item_id"]}
                  for issue in validation["issues"]))


def _figures(item):
    return {block["figure"]["asset_id"]: block for route in item["alternatives"]
            for block in route["blocks"] if block["type"] == "figure"}


def consolidate(reference, candidate, validation, tasks, trusted, rows, decisions, context_figures=()):
    """Keep accepted leaves exact, replace only fully supported leaves, and add no unverified marks."""
    final = copy.deepcopy(reference)
    previous = _items(final)
    proposed = _items(candidate)
    accepted = set(trusted)
    reviewed_baseline = set()
    if set(tasks) - previous.keys() or set(trusted) - tasks.keys():
        raise ValueError("Scored source structure and baseline differ")
    for qid, row in rows.items():
        predecessor = row.get("prior_item_digest")
        if qid in trusted and predecessor != fingerprint(previous[qid]):
            raise ValueError("Existing admission requires review of the exact prior version")
        if not row["guideline"]:
            if predecessor:
                raise ValueError("The independently checked prior item could not be projected")
            continue
        if not _candidate(tasks[qid][1]["allocation"], proposed.get(qid), validation, qid):
            row["issues"].extend(sorted({issue["category"] for issue in validation["issues"]
                                        if issue["level"] == "red" and issue.get("affected_id") in {qid, previous[qid]["item_id"]}}
                                       or {"canonical_projection_not_admitted"}))
            if predecessor:
                raise ValueError("The independently checked prior item did not pass canonical validation")
            continue
        before, after = previous[qid], proposed[qid]
        if (before["item_id"] != after["item_id"] or before["marks"]["observed"] != after["marks"]["observed"]):
            raise ValueError("Projection changed the source identity or allocation")
        after = copy.deepcopy(after)
        # Some figures were verified in an earlier replay of this exact crop.
        # Preserve them if the current text handoff has no corresponding block.
        original_figures = _figures(before)
        missing = original_figures.keys() - _figures(after).keys()
        retained = [{**copy.deepcopy(block), "block_id": f"{after['item_id']}_retained_figure_{index}"}
                    for index, (asset, block) in enumerate(original_figures.items()) if asset in missing]
        after["alternatives"][0]["blocks"][0:0] = retained
        before.clear()
        before.update(after)
        accepted.add(qid)
        if predecessor:
            reviewed_baseline.add(qid)

    def retotal(item):
        qid, marks = item["number"], item["marks"]
        if item["children"]:
            marks["computed"] = sum(retotal(child) for child in item["children"])
            marks["status"] = ("missing_observed" if marks["observed"] is None else
                               "match" if marks["observed"] == marks["computed"] else "mismatch")
        elif qid in tasks and qid not in accepted:
            # The source and earlier working remain in the bound baseline. Keep only owned figures in the draft.
            note = f"Pending source review. Printed allocation {marks['observed']}."
            item["alternatives"] = [{"alternative_id": item["item_id"] + "_pending", "label": "PRIMARY",
                "blocks": [{"type": "note", "text": note, "block_id": item["item_id"] + "_draft_note",
                            "source_refs": item["source_refs"]}, *_figures(item).values()],
                "marking_points": [], "marks_computed": 0, "source_refs": item["source_refs"]}]
            marks.update(computed=0, status="mismatch")
        return marks["computed"]

    totals = {}
    for question in final["questions"]:
        subtotal = question["subtotal"]
        subtotal["computed"] = sum(retotal(item) for item in question["items"])
        subtotal["status"] = ("missing_observed" if subtotal["observed"] is None else
                              "match" if subtotal["observed"] == subtotal["computed"] else "mismatch")
        totals[question["number"]] = subtotal["computed"]
    computed = sum(totals.values())
    if computed != sum(tasks[qid][1]["allocation"] for qid in accepted):
        raise ValueError("Consolidated verified marks do not reconcile")
    pending = [qid for qid in tasks if qid not in accepted]
    if any(previous[qid] != _items(reference)[qid] for qid in trusted - reviewed_baseline):
        raise ValueError("A previously admitted item changed")

    assets = {a["asset_id"]: a for a in final["source"]["assets"]}
    for asset in candidate["source"]["assets"]:
        incumbent = assets.get(asset["asset_id"])
        if incumbent and asset.get("sha256") != incumbent.get("sha256"):
            raise ValueError("Figure identity changed during projection")
        if not incumbent or asset.get("owner_question_id") in accepted - trusted:
            assets[asset["asset_id"]] = asset
    for qid, asset in context_figures:
        if asset["asset_id"] in assets or not previous[qid]["children"]:
            raise ValueError("Verified shared figure has no unique parent context")
        assets[asset["asset_id"]] = asset
        previous[qid]["context_blocks"] = [{"block_id": previous[qid]["item_id"] + "_shared_figure",
            "type": "figure", "figure": asset, "semantic_role": "supporting_figure",
            "source_refs": [{"file_id": "source_1", "page": asset["source_page"]}]}]
    final["source"]["assets"] = list(assets.values())
    final["totals"].update(computed=computed, status="mismatch" if pending else "match")
    final["exceptions"] = [_exception_record({
        "level": "amber", "category": "source_decision_pending" if qid in decisions else "conversion_evidence_pending",
        "affected_id": qid, "message": decisions.get(qid, "Conversion evidence requires further verification."),
    }) for qid in pending]
    final["audit"]["private_review_draft"] = {"pending_questions": pending, "source_rechecked_items": sorted(reviewed_baseline)}
    checked = validate_canonical(final)
    final["status"] = "render_ready" if not pending and checked["passed"] else "needs_review"
    return final, checked, accepted, pending, totals


def _shared_figures(reviews, visual):
    for qid, review in reviews.items():
        (source,) = [asset for asset in visual["assets"] if asset.get("question_refs") == [qid]
                     and asset["sha256"] == review["crop_sha256"] and asset["page"] == review["page"]]
        bounds, box = source["render_bbox"], review["figure_bbox"]
        if not (bounds[0] <= box[0] < box[2] <= bounds[2] and bounds[1] <= box[1] < box[3] <= bounds[3]):
            raise ValueError("The reviewed shared figure is outside its source occurrence")
        proof = fingerprint(["verified-shared-source-figure", qid, review])
        yield qid, {
            "asset_id": "source_figure_" + proof[:20], "sha256": source["sha256"],
            "source_file_id": "source_1", "storage_path": source["path"],
            "size_bytes": source["size_bytes"], "mime_type": source["mime_type"],
            "pixel_width": source["pixel_width"], "pixel_height": source["pixel_height"],
            "media_class": "substantive_figure", "source_page": source["page"],
            "owner_question_id": qid, "source_question_id": qid, "preservation_method": "source_crop",
            "page_bbox": source["page_bbox"], "crop_bounds": bounds, "owned_bbox": bounds,
            "evidence_bbox_union": box, "spatial_visual_group_id": proof[:20], "visual_evidence_ids": [proof],
        }


def _tag_figure_duplicates(memo, reviewed):
    for qid, displayed_values in reviewed.items():
        item = _items(memo)[qid]
        if item["marks"]["status"] != "match":
            raise ValueError("Figure duplication must be checked against an admitted item")
        for route in item["alternatives"]:
            (figure,) = [block["figure"] for block in route["blocks"] if block["type"] == "figure"]
            numeric_working = [block for block in route["blocks"] if block["type"] == "math"]
            if (str(figure["owner_question_id"]) != qid or
                    [block["math"]["canonical_latex"] for block in numeric_working] != displayed_values):
                raise ValueError("The reviewed figure does not duplicate the specified working")
            for block in numeric_working:
                block["display_duplicate_of_figure"] = figure["asset_id"]


def run(db, trial, job, source, ingestion, normalized, structure, visual, crops, progress, *, mode):
    reference_prefix = f"{trial.owner_id}/phase106-comparisons/{BASELINE}"
    baseline = db.download_json(BUCKET, f"{reference_prefix}/verification.json")
    reference = db.download_json(BUCKET, f"{reference_prefix}/canonical.json")
    trusted = {item["question_id"] for item in baseline["items"].values() if item["accepted"]}
    examples = _private_env("MEMO_PHASE108_GOLD_EXAMPLES")
    if len(examples) < 3 or len(packed(examples).encode()) > 12_000:
        raise ValueError("Private GOLD examples are outside the qualified envelope")
    tasks = _tasks(structure, normalized, visual, {row["path"]: row["data"] for row in crops},
                   job["id"], trial.source_sha256, reference, examples)
    progress("phase109_bound_source", {"scored_items": len(tasks), "printed_marks": sum(t[1]["allocation"] for t in tasks.values())})
    if (len(tasks) != 36 or sum(t[1]["allocation"] for t in tasks.values()) != 100
            or len(reference["questions"]) != 7
            or reference["audit"]["job_id"] != job["id"] or reference["source"]["files"][0]["sha256"] != trial.source_sha256
            or reference["totals"]["computed"] != 39 or reference["totals"]["expected"] != 100 or len(trusted) != 18):
        raise ValueError("Saved structural and mathematical baseline differs")
    if os.environ["GITHUB_RUN_ATTEMPT"] != "1" or not re.fullmatch(r"\d+", os.environ["GITHUB_RUN_ID"]):
        raise ValueError("Only the original authorised workflow may execute")
    output = f"{trial.owner_id}/phase108-comparisons/{os.environ['GITHUB_RUN_ID']}"
    if mode == "convert_plan":
        scope = {qid: {"item": t[5], "limits": t[-1], "marks": t[1]["allocation"]}
                 for qid, t in tasks.items() if qid not in trusted}
        manifest = {"scope": scope, "phase106_verified": sorted(trusted), "new_inference_calls": 0}
        progress("phase109_plan", manifest)
        files = {"plan.json": packed(manifest), "baseline-canonical.json": packed(reference)}
        files.update({f"source/Q{qid}.png": tasks[qid][4] for qid in scope})
        return {"private_archive_sha256": publish(db, output, "phase109-comparison.json", files), "new_inference_calls": 0}

    progress("phase109_saved_source_reviews")
    review = _private_env("MEMO_PHASE109_SOURCE_REVIEW")
    rows = _source_review(review, tasks, trial.source_sha256)
    decisions = review["decisions"]
    if (set(rows) & set(decisions) or decisions.keys() & trusted
            or {qid for qid, row in rows.items() if row.get("prior_item_digest")} != rows.keys() & trusted
            or decisions.keys() - tasks.keys()):
        raise ValueError("Reviewed items or decisions overlap admitted source")
    if mode == "convert_batch":
        scope = os.environ["MEMO_PHASE109_BATCH"].split(",")
        if not 1 <= len(scope) <= 5 or len(set(scope)) != len(scope) or set(scope) - tasks.keys() or (
            set(scope) & (trusted | rows.keys() | decisions.keys())
        ):
            raise ValueError("Batch is outside the authorised unresolved engineering scope")
        trial.require_source(db, job, trial.source_sha256, now=datetime.now(UTC))
        rpc = Phase107CreditRPC(db, os.environ["MEMO_PHASE107_WORKER_TOKEN"])
        balance = rpc.balance()
        history = historical_inventory(db)
        if (balance["history_digest"] != history["history_digest"] or balance["outstanding_nusd"]
                or balance["uncertain_nusd"]):
            raise ValueError("Financial inventory differs or contains unresolved commitments")
        progress("phase109_verified_balance", balance)
        batch = {}
        deadline = time.monotonic() + 40 * 60
        for qid in scope:
            task = tasks[qid]
            _, packet, _, _, _, key, prompts, _, limits = task
            balance = rpc.balance()
            available = min(balance["phase107_remaining_nusd"], balance["pilot_remaining_nusd"])
            needed = limits["primary"] + limits["moderation"]
            if available < needed:
                progress("phase109_capacity_blocked", {"question": qid, "shortfall_nusd": needed - available})
                break
            retained = {}

            def ask(stage, guideline=None):
                def persist_receipt(receipt):
                    path = f"{output}/{key}-{stage}-credit.json"
                    db.upload_json(BUCKET, path, receipt, upsert=False)
                    if db.download_json(BUCKET, path) != receipt:
                        raise ValueError("Financial receipt could not be reconciled")

                value, receipt = _provider(stage, prompts[stage] + (packed(guideline) if guideline else ""),
                                           SCHEMAS[stage], task, trial, job["id"], deadline, rpc, persist_receipt)
                retained[stage] = value
                db.upload_json(BUCKET, f"{output}/{key}-{stage}.json",
                               {"question": qid, "response": value, "provider": receipt}, upsert=False)
                progress("phase109_usage", {"question": qid, "stage": stage, "usage": receipt["usage"]})
                return value

            try:
                result = evaluate(ask("primary"), lambda draft: ask("moderation", draft),
                                  lambda draft: ask("verification", draft), packet)
                stop = False
            except ProviderError as error:
                result = {**retained, "guideline": None, "issues": [error.code]}
                stop = True
            batch[qid] = {**result, "crop_sha256": packet["crop_sha256"], "item_key": key}
            db.upload_json(BUCKET, f"{output}/{key}-result.json", batch[qid], upsert=False)
            progress("phase109_item", {"question": qid, "verified_guideline": bool(result["guideline"]), "issues": result["issues"]})
            if stop:
                break
        db.upload_json(BUCKET, f"{output}/batch.json", batch, upsert=False)
        if db.get_job(job["id"]) != job or _count_corrections(db, job["id"]):
            raise ValueError("The protected trial state changed")
        return {"items_completed": len(batch), "guided_items": sum(bool(r["guideline"]) for r in batch.values()),
                "financial_balance": rpc.balance(), "live_job_unchanged": True}

    runs = os.environ.get("PHASE103_SOURCE_RUN", "").split(",") if os.environ.get("PHASE103_SOURCE_RUN") else []
    for prior_run in runs:
        if not re.fullmatch(r"\d{1,20}", prior_run):
            raise ValueError("Invalid private batch run")
        prefix = f"{trial.owner_id}/phase108-comparisons/{prior_run}"
        batch = db.download_json(BUCKET, f"{prefix}/batch.json")
        for qid, row in batch.items():
            if (qid in trusted or qid in decisions or row["item_key"] != tasks[qid][5]
                    or row["crop_sha256"] != tasks[qid][1]["crop_sha256"]):
                raise ValueError("Saved batch overlaps or differs from its original source binding")
            if qid in rows:
                if qid not in review["items"] or "saved_model_evidence" in rows[qid]:
                    raise ValueError("There are multiple saved results for the same source crop")
                # An independent reading can resolve a verified transcript's
                # mismatch with the source. Keep the original response auditable.
                rows[qid]["saved_model_evidence"] = row
                continue
            if not row["guideline"] and row["issues"] == ["empty_or_duplicate_award"] and row.get("moderation"):
                checked = evaluate(row["primary"], lambda _: row["moderation"], lambda _: row.get("verification"), tasks[qid][1])
                rows[qid] = {**row, **checked, "saved_admission_issues": row["issues"]}
            else:
                rows[qid] = row
    progress("phase109_projection")
    projections = {}
    for qid, row in rows.items():
        if row["guideline"]:
            question, packet, figures, *_ = tasks[qid]
            try:
                projection = project(question, packet, row["guideline"], row, owned_figures=figures)
            except ValueError:
                row["guideline"] = None
                row["issues"].append("owned_source_projection_rejected")
                continue
            _, unresolved = build_semantic_plan({"questions": [projection]})
            if unresolved:
                row["issues"].append("unresolved_mark_semantic")
                row["unresolved_mark_codes"] = sorted({str(mark["source_shorthand"]) for mark in unresolved})
                row["guideline_not_projected"] = row.pop("guideline")
                row["guideline"] = None
                continue
            projections[qid] = projection
    experimental = {**structure, "questions": [projections.get(str(q["question_id"]), q) for q in structure["questions"]]}
    # Preserved and pending items come from the baseline. Only newly reviewed
    # marks are semantically classified during this audit-only handoff.
    semantic = interpret_semantics({**structure, "questions": list(projections.values())}, classifier=_offline_semantic)
    progress("phase109_candidate_validation")
    candidate, validation, _ = build_canonical_memo(job, ingestion, normalized, experimental, semantic, source)
    memo, checked, accepted, pending, totals = consolidate(
        reference, candidate, validation, tasks, trusted, rows, decisions,
        _shared_figures(review.get("context_figures", {}), visual),
    )
    _tag_figure_duplicates(memo, review.get("duplicate_figure_values", {}))
    remaining = {qid: rows.get(qid, {}).get("issues") or ["decision_pending" if qid in decisions else "not_yet_recovered"] for qid in pending}
    report = {"verified_item_count": len(accepted), "verified_marks": memo["totals"]["computed"],
              "verified_subtotals": totals, "admitted": [qid for qid in tasks if qid in accepted],
              "pending": remaining, "canonical_status": memo["status"], "canonical_validation": checked["passed"],
              "validation_categories": dict(Counter(issue["category"] for issue in checked["issues"])),
              "new_inference_calls": 0, "live_job_unchanged": db.get_job(job["id"]) == job and not _count_corrections(db, job["id"])}
    if not report["live_job_unchanged"]:
        raise ValueError("The protected trial state changed")
    progress("phase109_consolidated", report)
    files = {"canonical.json": packed(memo), "validation.json": packed(checked), "source-review.json": packed(review),
             "item-evidence.json": packed(rows)}
    try:
        draft_gaps = {"item_total_mismatch", "question_total_mismatch", "document_total_mismatch"} if pending else set()
        if any(issue["level"] == "red" and issue["category"] not in draft_gaps for issue in checked["issues"]):
            raise ValueError("An invariant outside the disclosed pending allocations failed")
        with tempfile.TemporaryDirectory() as root:
            by_digest = {row["sha256"]: row["data"] for row in crops}
            supplemental = {asset["asset_id"]: (by_digest[asset["sha256"]], asset["mime_type"])
                            for asset in memo["source"]["assets"] if asset.get("storage_path")}
            result = render_outputs(memo, source, root, supplemental_assets=supplemental, private_review_draft=bool(pending))
            files.update({"Form-3-Paper-1.docx": Path(result["docx_path"]).read_bytes(),
                          "Form-3-Paper-1.pdf": Path(result["pdf_path"]).read_bytes()})
            report["render"] = {"pages": result["page_count"], "docx": result["docx_preflight"]["passed"],
                                "pdf": result["pdf_preflight"]["passed"],
                                "native_math": result["docx_preflight"]["native_math_elements"]}
    except Exception as error:
        report["render_failure"] = getattr(error, "code", type(error).__name__)
    files["report.json"] = packed(report)
    report["private_archive_sha256"] = publish(db, output, "phase109-comparison.json", files)
    return report
