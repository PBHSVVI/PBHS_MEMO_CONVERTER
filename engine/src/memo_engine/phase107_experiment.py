"""Representative source-first comparison, isolated from production job writes."""

from __future__ import annotations

import copy
import json
import os
import time
from datetime import UTC, datetime

from jsonschema import Draft202012Validator

from .ai_router import ProviderError
from .canonical import build_canonical_memo
from .http import SupabaseRest
from .openai_adapter import OpenAIInterpreter, primary_request_ceiling
from .openai_credit import BUCKET
from .phase103_replay import _count_corrections, _offline_semantic
from .primary_guideline import (
    EDITOR, MAX_PROPOSAL_BYTES, MODERATOR, STYLE, VERSION, fingerprint, moderation_schema, packed,
    project_admitted, proposal_schema, source_packet, validate_proposal,
)
from .rolling_credit import Phase107CreditRPC, RollingRequestLedger, historical_inventory
from .semantic import interpret_semantics


# Experiment selection only. No source answer or numbering rule enters production logic.
REPRESENTATIVES = {"1.2", "4.1.2", "5.2.2", "5.2.5", "2.1"}
CONTROL = "2.1"
BASELINE = "46359407870"
PHASE_LIMIT = 250_000_000
EXPERIMENT_LIMIT = 77_119_625
REQUEST_LIMIT = 7_956_750


def prepare(structure, normalized, visual, crops, job_id, source_digest):
    result = {}
    for question in structure["questions"]:
        qid = str(question["question_id"])
        if qid not in REPRESENTATIVES:
            continue
        if qid in result:
            raise ValueError("Representative question occurrence is ambiguous")
        crop = crops[question["source_region_asset"]]
        packet, figures, asset = source_packet(question, structure, normalized, visual, crop)
        binding = fingerprint([job_id, source_digest, qid, packet["page"], packet["crop_sha256"]])
        editor_prompt = f"{EDITOR}\n{STYLE}\nSource packet\n{packed(packet)}"
        moderator_prefix = f"{MODERATOR}\nSource paper context and focused item\n{packed(packet)}\nComplete proposal\n"
        envelope = {
            "primary": primary_request_ceiling("primary", editor_prompt, proposal_schema(), crop),
            "moderation": primary_request_ceiling("moderation", moderator_prefix, moderation_schema(), crop,
                                                  extra_bytes=MAX_PROPOSAL_BYTES),
        }
        result[qid] = (question, packet, figures, asset, crop, binding, editor_prompt, moderator_prefix, envelope)
    if set(result) != REPRESENTATIVES:
        raise ValueError("Representative scope is incomplete")
    return result


def verify_connection(db, worker_token, expected_commitment=0):
    balance = Phase107CreditRPC(db, worker_token).balance()
    if balance["phase107_commitment_nusd"] != expected_commitment:
        raise ValueError("The hosted ledger differs from its qualified balance")
    probe = "/rest/v1/rpc/pbhs_phase107_balance"
    for headers, status in (
        ({}, 403),
        ({"X-PBHS-Phase107-Worker": "0" * 64}, 403),
        ({"X-PBHS-Phase107-Worker": worker_token, "User-Agent": "Mozilla/5.0"}, 401),
    ):
        try:
            db._request_bytes("POST", probe, body=b"{}", content_type="application/json", extra_headers=headers)
        except RuntimeError as error:
            if str(error).startswith(f"Supabase HTTP {status} "):
                continue
            raise
        raise ValueError("An unauthorized HTTPS balance probe was accepted")
    return {"worker_balance_verified": True, "missing_or_wrong_worker_token_denied": True,
            "browser_secret_key_denied": True, "balance": balance}


def _provider(stage, prompt, schema, task, trial, job_id, deadline, rpc, persist_receipt):
    _, packet, _, asset, crop, item, _, _, envelope = task
    if primary_request_ceiling(stage, prompt, schema, crop) > envelope[stage]:
        raise ValueError("Request differs from the qualified reservation envelope")
    trial.require_active(datetime.now(UTC))
    binding = fingerprint([VERSION, stage, packet["crop_sha256"], prompt, schema])
    ledger = RollingRequestLedger(
        rpc, job=job_id, source_digest=trial.source_sha256, item=item, purpose=stage, request_digest=binding,
        persist_receipt=persist_receipt,
    )
    env = {**os.environ, "MEMO_LUNA_BOUND_JOB": job_id, "MEMO_JOB_ID": job_id}
    response = OpenAIInterpreter(ledger, env, job_id=job_id).primary_guideline(
        stage, prompt, schema, crop, asset["mime_type"], deadline=deadline,
    )
    return response.value, {"request_digest": binding, "model": response.model, "usage": response.usage}


def evaluate(task, *, editor, moderator, checkpoint, preserve_original=False):
    question, packet, figures, _, _, _, editor_prompt, moderator_prefix, _ = task
    proposal, editor_receipt = editor(editor_prompt)
    checkpoint("primary", {"packet": packet, "proposal": proposal, "provider": editor_receipt})
    issues = validate_proposal(proposal, packet, figures)
    codes = {award["id"]: award["code"] for award in proposal["awards"]}
    summary = {"step_count": len(proposal["steps"]),
               "route_award_codes": [[codes.get(key) for key in route["awards"]] for route in proposal["routes"]]}
    if issues and issues != ["teacher_decision"]:
        return {"proposal": proposal, "issues": issues, "moderated": False, "admitted": False,
                "proposal_summary": summary, "moderation_decision": None}
    moderated, moderator_receipt = moderator(moderator_prefix + packed(proposal))
    checkpoint("moderation", {"proposal_digest": fingerprint(proposal), "findings": moderated,
                              "provider": moderator_receipt, "crop_sha256": packet["crop_sha256"]})
    if issues == ["teacher_decision"]:
        unanimously_unresolved = (Draft202012Validator(moderation_schema()).is_valid(moderated)
                                  and moderated["decision"] == "teacher_decision" and bool(moderated["reason"].strip()))
        return {
            "issues": ["teacher_decision"] if unanimously_unresolved else ["source_decision_not_independently_confirmed"],
            "moderated": True, "admitted": False,
            "proposal_summary": summary, "moderation_decision": moderated["decision"],
            **({"teacher_review": {**{key: proposal[key] for key in (
                "issue", "teacher_suggestion", "teacher_consequence", "steps", "routes", "awards")},
                "crop_sha256": packet["crop_sha256"], "moderator_reason": moderated["reason"]}} if unanimously_unresolved else {}),
        }
    target = copy.deepcopy(question) if preserve_original else question
    issues = project_admitted(target, proposal, moderated, packet, figures, proof=fingerprint([packet, proposal]))
    return {"issues": issues, "moderated": True, "admitted": not issues, "projected": target if not issues else None,
            "proposal_summary": summary, "moderation_decision": moderated["decision"]}


def run(db, trial, job, source, ingestion, normalized, structure, visual, crops, progress, *, paid=False):
    job_id = job["id"]
    tasks = prepare(structure, normalized, visual, crops, job_id, trial.source_sha256)
    prefix = f"{trial.owner_id}/phase106-comparisons/{BASELINE}"
    earlier = db.download_json(BUCKET, f"{prefix}/verification.json")
    baseline = {row["question_id"]: row for row in earlier["items"].values()}
    reference = db.download_json(BUCKET, f"{prefix}/canonical.json")
    validation = db.download_json(BUCKET, f"{prefix}/validation.json")
    if (len(baseline) != 36 or not baseline[CONTROL]["accepted"]
            or any(baseline[qid]["accepted"] for qid in REPRESENTATIVES - {CONTROL})
            or reference["audit"]["job_id"] != job_id
            or reference["source"]["files"][0]["sha256"] != trial.source_sha256):
        raise ValueError("The representative before-state differs from its qualified baseline")
    finance = historical_inventory(db)
    proposed = sum(sum(task[-1].values()) for task in tasks.values())
    plan = {
        "historical_credit": finance,
        "additional_authorisation_nusd": PHASE_LIMIT,
        "maximum_requests": 2 * len(tasks),
        "proposed_envelopes_nusd": {qid: task[-1] for qid, task in tasks.items()},
        "rolling_scope_request_limits": {task[5]: task[-1] for task in tasks.values()},
        "authorisation_window": {"not_before": trial.not_before.isoformat(), "expires_at": trial.expires_at.isoformat()},
        "combined_proposal_nusd": proposed,
        "plan_within_ceilings": 0 < proposed <= min(PHASE_LIMIT, finance["remaining_pilot_after_legacy_headroom_nusd"]),
        "trial_window_active": trial.not_before <= datetime.now(UTC) <= trial.expires_at,
        "qualified_baseline": {"marks": reference["totals"]["computed"], "items": sum(row["accepted"] for row in baseline.values()),
                               "validation_issues": validation["issue_count"]},
        "representatives": [{
            "question": qid, "marks": task[1]["allocation"], "page": task[1]["page"],
            "control_previously_admitted": baseline[qid]["accepted"],
            "preexisting_structure_mark_count": len(task[0].get("mark_points") or []),
            "legacy_issues": (baseline[qid].get("editor") or baseline[qid]["admission"])["rejection_reasons"],
        } for qid, task in tasks.items()],
    }
    progress("phase107_representative_plan", plan)
    if not paid:
        if db.get_job(job_id) != job or _count_corrections(db, job_id):
            raise ValueError("Live job changed during read-only qualification")
        return {**plan, "new_inference_calls": 0, "live_job_unchanged": True}

    if (not plan["plan_within_ceilings"] or proposed != EXPERIMENT_LIMIT
            or max(cap for task in tasks.values() for cap in task[-1].values()) != REQUEST_LIMIT
            or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"):
        raise ValueError("Only an original, financially qualified dispatch is eligible")
    trial.require_source(db, job, trial.source_sha256, now=datetime.now(UTC))
    rpc = Phase107CreditRPC(db, os.environ["MEMO_PHASE107_WORKER_TOKEN"])
    balance = rpc.balance()
    if (balance["history_digest"] != finance["history_digest"]
            or balance["phase107_commitment_nusd"] != 0
            or proposed > min(balance["phase107_remaining_nusd"], balance["pilot_remaining_nusd"])):
        raise ValueError("The transactional balance differs from the reconciled historical inventory")
    run_id = str(int(os.environ["GITHUB_RUN_ID"]))
    if not run_id.isdigit():
        raise ValueError("Invalid private comparison run")
    output = f"{trial.owner_id}/phase107-comparisons/{run_id}"
    outcomes = {}
    deadline = time.monotonic() + 24 * 60
    for qid, task in tasks.items():
        def checkpoint(stage, value):
            db.upload_json(BUCKET, f"{output}/{task[5]}-{stage}.json", value, upsert=False)

        def ask(stage, prompt, schema):
            def retain_receipt(value):
                path = f"{output}/{task[5]}-{stage}-credit.json"
                db.upload_json(BUCKET, path, value, upsert=False)
                if db.download_json(BUCKET, path) != value:
                    raise ValueError("Private financial receipt does not match its durable copy")

            try:
                value, receipt = _provider(stage, prompt, schema, task, trial, job_id, deadline, rpc, retain_receipt)
            except ProviderError as error:
                progress("phase107_provider_blocked", {"question": qid, "purpose": stage, "code": error.code})
                raise
            progress("phase107_request_usage", {"question": qid, "purpose": stage, "usage": receipt["usage"]})
            return value, receipt

        result = evaluate(task, editor=lambda prompt: ask("primary", prompt, proposal_schema()),
                          moderator=lambda prompt: ask("moderation", prompt, moderation_schema()),
                          checkpoint=checkpoint)
        if result.get("teacher_review"):
            checkpoint("review", result["teacher_review"])
        if result["admitted"]:
            ref = task[3]["path"]
            structure["exceptions"] = [row for row in structure["exceptions"] if not (
                row.get("affected_id") == qid and row.get("category") in {
                    "visual_evidence_uncertain", "visual_math_notation_uncertain",
                } and row.get("suggestions") and all(
                    suggestion.get("rendered_asset_ref") == ref for suggestion in row["suggestions"]
                )
            )]
        outcomes[qid] = {key: result[key] for key in ("issues", "moderated", "admitted",
                                                     "proposal_summary", "moderation_decision")}
        outcomes[qid]["admitted_marks"] = task[1]["allocation"] if result["admitted"] else 0
        progress("phase107_item", {"question": qid, **outcomes[qid]})
    semantic = interpret_semantics(structure, classifier=_offline_semantic)
    canonical, final_validation, _ = build_canonical_memo(job, ingestion, normalized, structure, semantic, source)
    db.upload_json(BUCKET, f"{output}/canonical.json", canonical, upsert=False)
    db.upload_json(BUCKET, f"{output}/validation.json", final_validation, upsert=False)
    if db.get_job(job_id) != job or _count_corrections(db, job_id):
        raise ValueError("Live job changed during private comparison")
    admitted_new = [item for qid, item in outcomes.items() if qid != CONTROL and item["admitted"]]
    return {"items": outcomes, "transactional_credit": rpc.balance(), "live_job_unchanged": True,
            "cumulative": {"verified_items": plan["qualified_baseline"]["items"] + len(admitted_new),
                           "verified_marks": plan["qualified_baseline"]["marks"] +
                           sum(item["admitted_marks"] for item in admitted_new)},
            "full_form3_render_ready": canonical["status"] == "render_ready",
            "representative_requires_independent_controller_review": True}


if __name__ == "__main__":
    try:
        print("Phase 10.7C restricted HTTPS connection " + json.dumps(
            verify_connection(SupabaseRest(), os.environ["MEMO_PHASE107_WORKER_TOKEN"],
                              int(os.environ.get("MEMO_PHASE107_EXPECTED_COMMITMENT", "0"))), sort_keys=True,
        ))
    except Exception as error:
        raise SystemExit(f"Phase 10.7C restricted HTTPS connection failed ({type(error).__name__})") from None
