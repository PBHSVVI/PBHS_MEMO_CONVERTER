"""Isolated replay of the bound Luna trial. Never updates a memo job."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from .ai_router import ProviderError
from .canonical import build_canonical_memo
from .guideline_verification import CHECKS, _with_repairs, verify_guideline
from .http import SupabaseRest
from .ingestion import ingest_bytes, validate_source_path
from .luna_trial import AUTHORIZATION_ENV, BINDING_PATH, LunaTrial
from .marking_interpretation import interpret_marking
from .normalization import normalize_source
from .openai_adapter import OpenAIInterpreter
from .openai_credit import (
    BUCKET, CUMULATIVE_CEILING_NUSD, PBHS_URL, TRIAL_SLOT_CEILING_NUSD, CreditLedger, reconcile_ledger,
)
from .phase7_5 import enrich_structure_phase7_5
from .provider_fabric import (
    PRIVACY_SCHOOL_PRIVATE, TASK_VISUAL_INTERPRETATION, ProviderTaskRequest, default_provider_registry,
)
from .renderer import render_outputs
from .semantic import interpret_semantics
from .structure import extract_structure
from .visual_coordinates import openai_crop_pixels
from .visual_evidence import (
    _vision_schema, bind_scanned_pdf_evidence, ensure_visual_evidence_ids,
    fuse_visual_evidence, validate_visual_response, visual_cache_is_complete, visual_system_prompt,
)


FIGURE_TARGETS = frozenset({"3.3", "5.1.3", "7.1.1"})
VISUAL_TARGETS = FIGURE_TARGETS | {"7.1.2.3"}
SOLUTION_KINDS = {"answer", "answer_working", "diagram_entry"}


def _offline_semantic(*args, **kwargs):
    raise RuntimeError("Offline replay cannot make semantic provider calls")


def _count_corrections(db: SupabaseRest, job_id: str) -> int:
    rows = db._request_json("GET", f"/rest/v1/corrections?job_id=eq.{job_id}&select=id&limit=1")
    return len(rows)


def _request_plan(questions: list[dict], capacity: dict) -> dict:
    targets = sorted(q["question_id"] for q in questions if (
        not any(e["kind"] in SOLUTION_KINDS for e in q.get("visual_evidence", []))
        or (q["question_id"] in FIGURE_TARGETS and not q.get("spatial_visual_groups"))
    ))
    if not set(targets) <= VISUAL_TARGETS:
        raise ValueError("Additional recognition regions require a revised plan")
    requests = len(targets) + 2 * len(questions)
    available = capacity["available_trial_slots"]
    if requests > available or capacity["supervised_worst_case_nusd"] > CUMULATIVE_CEILING_NUSD:
        raise ValueError("The proposed calls exceed the authorised ledger capacity")
    extras = min(4, available - requests)
    repairs = extras // 2
    return {
        "visual_questions": targets, "marking": len(questions), "guideline_verify": len(questions),
        "repairs": repairs, "semantic": extras - repairs,
        "maximum_requests": requests + extras,
        "maximum_new_reservation_nusd": (requests + extras) * TRIAL_SLOT_CEILING_NUSD,
        "available_trial_slots": available,
    }


def _recognise_crop(interpreter, question: dict, asset: dict, crop: bytes, source_digest: str) -> dict:
    qid, page, path = question["question_id"], asset["page"], asset["path"]
    digest = hashlib.sha256(crop).hexdigest()
    if digest != asset["sha256"]:
        raise ValueError("Focused crop differs from its source evidence")
    request = ProviderTaskRequest(
        task_type=TASK_VISUAL_INTERPRETATION, region_id=path,
        current_question_owner=qid, source_question=qid, source_page=page,
        source_digest=source_digest, crop_digest=digest, crop_bytes=crop, crop_mime_type="image/png",
        interpretation_schema_version="1.0", task_prompt_version="visual-evidence-v1",
        privacy_classification=PRIVACY_SCHOOL_PRIVATE,
        prompt=visual_system_prompt() + "\nRead only the source question and visible working in this focused crop. "
        f"The printed anchor is {qid}. Never complete an absent step or invent a mark. "
        "Distinguish a candidate answer, working and teacher annotation. Transcribe every visible "
        "given and response symbol exactly and keep the original diagram relationships.",
        response_schema=_vision_schema(page),
    )
    spec = default_provider_registry(interpreter.env)["openai"]
    result = interpreter.visual(request, spec, time.monotonic() + 75, 1, time.monotonic)
    return validate_visual_response(
        {**result.normalized_result, "provider": result.provider_id, "model": result.model_id},
        {**asset, "asset_path": path, "printed_text": question.get("source_line") or ""},
    )


def _render_private(db: SupabaseRest, prefix: str, canonical: dict, source: bytes, crops: list[dict]) -> dict:
    by_digest = {item["sha256"]: item["data"] for item in crops}
    supplemental = {item["asset_id"]: (by_digest[item["sha256"]], item["mime_type"])
                    for item in canonical["source"]["assets"] if item.get("storage_path")}
    with tempfile.TemporaryDirectory() as target:
        folder = Path(target)
        validation = render_outputs(canonical, source, folder, supplemental_assets=supplemental)
        for name, mime in (
            ("memo.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            ("memo.pdf", "application/pdf"),
        ):
            db.upload_object(BUCKET, f"{prefix}/{name}", (folder / name).read_bytes(),
                             content_type=mime, upsert=False)
    return {"pages": validation["page_count"], "docx_preflight": validation["docx_preflight"]["passed"],
            "pdf_preflight": validation["pdf_preflight"]["passed"],
            "native_math": validation["docx_preflight"].get("native_math_elements")}


def _bound_job(db: SupabaseRest, trial: LunaTrial) -> dict:
    if db.base != PBHS_URL:
        raise ValueError("Unexpected storage project")
    binding = db.download_json(BUCKET, BINDING_PATH)
    job_id = str(UUID(binding["job_id"]))
    job = db.get_job(job_id)
    if binding != {"job_id": job_id, "owner_id": trial.owner_id, "source_sha256": trial.source_sha256}:
        raise ValueError("Saved binding differs")
    created = datetime.fromisoformat(job["created_at"])
    trial.require_source(db, job, job["source_sha256"], now=created)
    if job["status"] != "needs_review" or _count_corrections(db, job_id):
        raise ValueError("Replay requires the preserved uncorrected trial")
    return job


def inspect_comparison(db: SupabaseRest, trial: LunaTrial, comparison_run: str) -> dict:
    job = _bound_job(db, trial)
    if not re.fullmatch(r"\d{1,20}", comparison_run):
        raise ValueError("Invalid comparison run")
    prefix = f"{trial.owner_id}/phase103-comparisons/{comparison_run}"
    canonical = db.download_json(BUCKET, f"{prefix}/canonical.json")
    verification = db.download_json(BUCKET, f"{prefix}/verification-checkpoint.json")
    if canonical["audit"]["job_id"] != job["id"]:
        raise ValueError("Comparison belongs to another job")
    if [file["sha256"] for file in canonical["source"]["files"]] != [trial.source_sha256]:
        raise ValueError("Comparison belongs to another source")
    outcomes = []
    contracts = []
    for row in verification["items"].values():
        provider = row.get("verification") or {}
        decision = provider.get("decision")
        missing = [] if row.get("accepted") else [
            check for check in CHECKS if (provider.get("checks") or {}).get(check) is not True
        ]
        repair = _with_repairs(row["draft"], provider) if decision == "repairable" and not row.get("repaired") else None
        admission = row["admission"]
        if repair is not None or (decision == "verified" and not row["accepted"]) or row["question_id"] == "4.1.2":
            draft = row["draft"]
            solutions = {entry["evidence_id"]: f"S{index + 1}"
                         for index, entry in enumerate(draft["observations"])
                         if entry["evidence_id"] in draft["solution_ids"]}
            selected = {item["id"] for item in admission["selected_ids"] if item["resolves_as_criterion"]}
            scheme = admission["scheme"]
            contracts.append({
                "question": row["question_id"], "decision": decision,
                "selection_mode": admission["selection_mode"],
                "criterion_namespace": len(selected),
                "solution_namespace": sum(item["resolves_as_solution_evidence"] for item in admission["selected_ids"]),
                "explicit_points_preserved": admission["explicit_points_preserved"],
                "open_source_instructions": len(admission["unresolved_source_instruction_ids"]),
                "ambiguities_resolved": admission["ambiguities_resolved"],
                "branch_totals": scheme["branch_totals"],
                "reasons": admission["rejection_reasons"],
                "solution_kinds": {solutions[item["evidence_id"]]: item["kind"] for item in draft["observations"]
                                   if item["evidence_id"] in solutions},
                "alternative_markers": [
                    {"solution_label": solutions[item["evidence_id"]],
                     "position": "leading" if re.match(r"(?i)^\s*or\b", item["transcription"]) else "inline"}
                    for item in draft["observations"] if item["evidence_id"] in solutions
                    and re.search(r"\bor\b", item.get("transcription") or "", re.I)
                ],
                "criterion_links": [
                    {"code": point.get("code"), "count": point.get("count"), "branch": point["alternative"],
                     "solution_labels": [solutions.get(key, "unbound") for key in point["solution_evidence_ids"]]}
                    for point in draft["criteria"] if point["criterion_id"] in selected
                    or (admission["selection_mode"] == "legacy_solution_ids" and point["category"] != "ambiguous")
                ],
                "replacement_links": [
                    {"code": point["code"], "count": point["count"], "branch": point["alternative"],
                     "solution_labels": [solutions.get(key, "unbound") for key in point["solution_evidence_ids"]]}
                    for point in provider.get("criteria", [])
                ],
                "proposed_readings": len(provider.get("readings", [])),
                "proposed_figures": len(provider.get("figure_bounds", [])),
                "outside_crop": sum(len(point["outside_verified_crop"]) for point in scheme["criteria"]),
                "invalid_links": sum(len(point["invalid_links"]) for point in scheme["criteria"]),
                "wrong_branch": sum(len(point["wrong_alternative_links"]) for point in scheme["criteria"]),
                "duplicate_links": sum(len(point["duplicate_links"]) for point in scheme["criteria"]),
            })
        outcomes.append({
            "question": row["question_id"], "decision": decision, "admitted": row["accepted"],
            "failed_checks": missing,
            "repaired": bool(row.get("repaired")),
            "verifiable_repair_packet": repair is not None,
            "printed_allocation": row["draft"]["printed_total"],
            "new_criteria_count": len(provider.get("criteria") or []),
        })
    return {
        "computed_total": canonical["totals"]["computed"],
        "status": canonical["status"],
        "decisions": dict(Counter(row["decision"] for row in outcomes)),
        "questions": sorted(outcomes, key=lambda row: tuple(map(int, row["question"].split(".")))),
        "admission_contracts": contracts,
        "exceptions_by_question": {
            category: sorted({identifier for ex in canonical["exceptions"] if ex["category"] == category
                              for identifier in ex["affected_ids"]})
            for category in sorted({ex["category"] for ex in canonical["exceptions"]})
        },
        "additional_inference_calls": 0,
    }


def _reuse_comparison(db, trial, job, comparison_run, visual, crop_bytes):
    if not re.fullmatch(r"\d{1,20}", comparison_run):
        raise ValueError("Invalid private comparison run")
    prefix = f"{trial.owner_id}/phase103-comparisons/{comparison_run}"
    reference = db.download_json(BUCKET, f"{prefix}/canonical.json")
    if reference["audit"]["job_id"] != job["id"] or [item["sha256"] for item in reference["source"]["files"]] != [trial.source_sha256]:
        raise ValueError("Comparison identity differs from the bound source")
    saved_marking = db.download_json(BUCKET, f"{prefix}/marking-checkpoint.json")
    saved_verification = db.download_json(BUCKET, f"{prefix}/verification-checkpoint.json")
    if saved_marking["job_id"] != job["id"] or saved_verification.get("job_id", job["id"]) != job["id"]:
        raise ValueError("Saved checkpoint belongs to another job")
    reread = db.download_json(BUCKET, f"{prefix}/evidence/7.1.2.3.json")
    observed = reread["evidence"] + reread["mark_changes"]
    paths = {item["rendered_asset_ref"] for item in observed}
    if len(paths) != 1:
        raise ValueError("Saved reread has no unique focused crop")
    path = paths.pop()
    asset = next(row for row in visual["assets"] if row["path"] == path)
    if asset["question_refs"] != ["7.1.2.3"] or hashlib.sha256(crop_bytes[path]).hexdigest() != asset["sha256"]:
        raise ValueError("Saved reread focus differs")
    provenance = reread["coordinate_provenance"]
    regenerated = openai_crop_pixels(provenance["provider_response"], asset["pixel_width"], asset["pixel_height"])
    if regenerated["coordinate_provenance"] != provenance:
        raise ValueError("Saved reread provenance differs")
    for item in observed:
        if (item["page"] != asset["page"] or item["render_bbox"] != asset["render_bbox"]
                or item["provider_response_digest"] != provenance["provider_response_digest"]):
            raise ValueError("Saved observation moved outside its exact verified crop")
    visual["evidence"].extend(reread["evidence"])
    visual["mark_changes"].extend(reread["mark_changes"])
    ensure_visual_evidence_ids(visual["evidence"])
    return saved_marking, saved_verification


def _repair_packet_inventory(checkpoint: dict) -> list[dict]:
    inventory = []
    for entry in checkpoint["items"].values():
        outcome = entry["verification"]
        draft = entry["draft"]
        if outcome.get("decision") != "repairable" or entry.get("repaired"):
            continue
        revised = _with_repairs(draft, outcome)
        if revised is None:
            continue
        previous = {e["evidence_id"]: e for e in draft["observations"]}
        changed_math = sum(
            re.sub(r"\s+", "", item.get("normalized_math") or "")
            != re.sub(r"\s+", "", previous[item["evidence_id"]].get("normalized_math") or "")
            for item in outcome["readings"]
        )
        def award_shapes(packet):
            return Counter((p["count"], p["code"], p["alternative"], tuple(sorted(p["solution_evidence_ids"])))
                           for p in packet["criteria"])

        inventory.append({
            "question": entry["question_id"],
            "replacement_readings": len(outcome["readings"]),
            "changed_normalized_math": changed_math,
            "award_contract_changed": award_shapes(draft) != award_shapes(revised),
            "figure_bounds_changed": bool(outcome["figure_bounds"]),
            "independent_verification_required": True,
        })
    return sorted(inventory, key=lambda row: tuple(map(int, row["question"].split("."))))


def replay(db: SupabaseRest, trial: LunaTrial, progress, *, targeted: bool = False, comparison_run: str = "",
           quality_mode: str = "") -> dict:
    started = time.monotonic()
    progress("authorisation")
    job = _bound_job(db, trial)
    job_id = job["id"]
    source = db.download_object(BUCKET, validate_source_path(job))
    if hashlib.sha256(source).hexdigest() != trial.source_sha256:
        raise ValueError("Original source digest differs")

    progress("download")
    prefix = f"{trial.owner_id}/{job_id}/internal"
    stored = {name: db.download_json(BUCKET, f"{prefix}/{name}.json") for name in (
        "ingestion", "normalized", "structure", "canonical", "validation",
        "visual/evidence", "visual/evidence.checkpoint", "marking_interpretation", "guideline_verification",
    )}
    saved = stored["visual/evidence"]
    archived = db.download_json(BUCKET, f"{prefix}/revisions/luna-before-attempt-3/visual/evidence.json")
    if not visual_cache_is_complete(saved, trial.source_sha256) or saved["job_id"] != job_id:
        raise ValueError("Saved recognition is incomplete or belongs to another job")
    if saved["coordinate_responses"] != archived["coordinate_responses"]:
        raise ValueError("Saved visual responses differ from the preserved first pass")
    if any(row["provider"] != "openai" for row in saved["runs"]):
        raise ValueError("Unexpected provider in saved visual evidence")

    progress("layout")
    ingestion = ingest_bytes(job, source)
    normalized = normalize_source(job, source, ingestion)
    structure = enrich_structure_phase7_5(extract_structure(normalized), normalized)
    structure_summary = {
        **structure["summary"],
        "allocations": sum(type(q.get("printed_marks")) is int for q in structure["questions"]),
        "printed_allocation_total": sum(q.get("printed_marks") or 0 for q in structure["questions"]),
        "categories": dict(Counter(e["category"] for e in structure["exceptions"])),
    }
    progress("layout_result", structure_summary)
    progress("coordinate_replay")
    visual, crops = bind_scanned_pdf_evidence(source, normalized, saved)
    crop_bytes = {row["path"]: row["data"] for row in crops}
    if comparison_run:
        progress("saved_comparison")
        stored["marking_interpretation"], stored["guideline_verification"] = _reuse_comparison(
            db, trial, job, comparison_run, visual, crop_bytes,
        )
    structure = fuse_visual_evidence(structure, visual)
    if quality_mode in {"convert_plan", "convert_batch", "convert_render"}:
        from .phase109_conversion import run

        progress("phase109_conversion")
        return run(db, trial, job, source, ingestion, normalized, structure, visual, crops, progress, mode=quality_mode)
    if quality_mode in {"authoring_plan", "authoring", "authoring_recheck"}:
        from .phase108_experiment import run

        progress("phase108_authoring")
        return run(db, trial, job, source, ingestion, normalized, structure, visual, crop_bytes, progress,
                   paid=quality_mode == "authoring",
                   saved_run=os.environ["PHASE103_SOURCE_RUN"] if quality_mode == "authoring_recheck" else None)
    if quality_mode in {"primary_plan", "primary_representative"}:
        from .phase107_experiment import run

        progress("phase107_source_first")
        return run(db, trial, job, source, ingestion, normalized, structure, visual, crop_bytes, progress,
                   paid=quality_mode == "primary_representative")
    started_counts = Counter()
    original_ledger = reconcile_ledger(db)
    request_plan: dict = {}
    interpreter = marking_callback = verification_callback = None
    semantic_callback = _offline_semantic
    progress_checkpoint = verification_checkpoint = None
    private_prefix = ""
    output = None
    if targeted:
        progress("plan")
        trial.require_source(db, job, hashlib.sha256(source).hexdigest(), now=datetime.now(UTC))
        scored = [q for q in structure["questions"] if not q["context_only"]]
        if (len(scored) != 36 or any(type(q.get("printed_marks")) is not int for q in scored)
                or sum(q["printed_marks"] for q in scored) != 100
                or not any(q["question_id"] == "3.1.2" for q in scored)
                or structure_summary["categories"]):
            raise ValueError("Corrected source structure did not pass the trial plan guard")
        request_plan = _request_plan(scored, original_ledger)
        progress("request_plan", request_plan)
        run_id = os.environ["GITHUB_RUN_ID"]
        if not re.fullmatch(r"\d{1,20}", run_id) or os.environ.get("GITHUB_RUN_ATTEMPT") != "1":
            raise ValueError("Paid replay can only run once per authorised dispatch")
        # Private owner-only comparison namespace outside every live memo job prefix.
        private_prefix = f"{trial.owner_id}/phase103-comparisons/{run_id}"
        interpreter = OpenAIInterpreter(
            CreditLedger(db, bound_trial_job_id=job_id),
            {**os.environ, "MEMO_LUNA_BOUND_JOB": job_id, "MEMO_JOB_ID": job_id},
            job_id=job_id,
        )

        def bounded(stage, limit, delegate):
            def call(*args, **kwargs):
                trial.require_active(datetime.now(UTC))
                if started_counts[stage] >= limit or sum(started_counts.values()) >= request_plan["maximum_requests"]:
                    raise ProviderError("OPENAI_REQUEST_BUDGET_EXCEEDED", "The isolated replay plan has no remaining requests.")
                started_counts[stage] += 1
                progress("provider_attempt", {"stage": stage, "number": started_counts[stage]})
                return delegate(*args, **kwargs)
            return call

        read_crop = bounded("visual", len(request_plan["visual_questions"]), _recognise_crop)
        marking_callback = bounded("marking", request_plan["marking"], interpreter.marking)
        verification_callback = bounded("guideline_verify", request_plan["guideline_verify"] + request_plan["repairs"],
                                        interpreter.verify_guideline)
        semantic_callback = bounded("semantic", request_plan["semantic"], interpreter.semantic)
        assets = {item["path"]: item for item in visual["assets"]}
        if request_plan["visual_questions"]:
            for question in scored:
                if question["question_id"] not in request_plan["visual_questions"]:
                    continue
                path = question["source_region_asset"]
                reading = read_crop(interpreter, question, assets[path], crop_bytes[path], trial.source_sha256)
                # A reread supplements exact source evidence without replacing the original.
                visual["evidence"].extend(reading["evidence"])
                visual["mark_changes"].extend(reading["mark_changes"])
                ensure_visual_evidence_ids(visual["evidence"])
                db.upload_json(BUCKET, f"{private_prefix}/evidence/{question['question_id']}.json",
                               reading, upsert=False)
            structure = fuse_visual_evidence(
                enrich_structure_phase7_5(extract_structure(normalized), normalized), visual,
            )
        def progress_checkpoint(record):
            db.upload_json(BUCKET, f"{private_prefix}/marking-checkpoint.json", record)

        def verification_checkpoint(record):
            db.upload_json(BUCKET, f"{private_prefix}/verification-checkpoint.json", record)

    progress("marking_replay")
    marked, marking = interpret_marking(
        structure, normalized, visual, cached=stored["marking_interpretation"],
        interpreter=marking_callback, progress=progress_checkpoint,
    )
    verify_caps = ({"max_calls": request_plan["guideline_verify"] + request_plan["repairs"],
                    "max_repairs": request_plan["repairs"]} if targeted else {})
    quality = None
    quality_financials = None
    prior_quality = None
    followup_modes = {"quality_followup_plan", "quality_followup", "quality_followup_cached"}
    if quality_mode:
        from .phase105_recovery import QuestionRecovery

        progress("quality_plan")
        quality = QuestionRecovery(db, trial, job, structure, visual, crop_bytes)
        prepare = verify_guideline(
            copy.deepcopy(marked), normalized, visual, load_crop=crop_bytes.__getitem__,
            verifier=None, cached=stored["guideline_verification"], editor=quality.prepare,
        )
        if quality_mode in {"quality_audit", "quality_cached"} | followup_modes:
            prior_quality = quality.reuse(prepare, os.environ["PHASE105_RESPONSE_RUN"])
            progress("quality_responses_reused", {"count": len(quality.results)})
            run_id = os.environ["GITHUB_RUN_ID"]
            if not re.fullmatch(r"\d{1,20}", run_id):
                raise ValueError("Invalid private replay run")
            private_prefix = f"{trial.owner_id}/phase105-comparisons/{run_id}"
            if quality_mode in followup_modes:
                from .phase106_recovery import PHASE105_FINAL_RUN, prepare_followup, reuse_followup, run_followup

                progress("phase106_saved_baseline")
                baseline = db.download_json(BUCKET, f"{trial.owner_id}/phase105-comparisons/{PHASE105_FINAL_RUN}/verification.json")
                if (set(baseline["items"]) != set(prior_quality["items"])
                        or sum(row["accepted"] for row in baseline["items"].values()) != 18):
                    raise ValueError("The final Phase 10.5 verification record is incomplete")
                prior_quality = baseline
                if quality_mode == "quality_followup_cached":
                    receipt = reuse_followup(quality, prior_quality, os.environ["PHASE106_RESPONSE_RUN"])
                    if any(row["accepted"] and not receipt["items"][key]["accepted"]
                           for key, row in prior_quality["items"].items()):
                        raise ValueError("The paid Phase 10.6 run lost an admitted item")
                    prior_quality = receipt
                    private_prefix = f"{trial.owner_id}/phase106-comparisons/{run_id}"
                    progress("phase106_responses_reused", {"count": len(quality.results)})
                else:
                    targets, request_plan = prepare_followup(quality, prior_quality)
                    progress("phase106_request_plan", request_plan)
                if quality_mode == "quality_followup":
                    trial.require_source(db, job, hashlib.sha256(source).hexdigest(), now=datetime.now(UTC))
                    private_prefix = f"{trial.owner_id}/phase106-comparisons/{run_id}"
                    quality_financials = run_followup(quality, targets, run_id, private_prefix, progress)
                    progress("phase106_credit_reconciled", quality_financials)
        else:
            request_plan = quality.plan(prepare)
            progress("quality_request_plan", request_plan)
        if quality_mode == "quality_recovery":
            run_id = os.environ["GITHUB_RUN_ID"]
            if not re.fullmatch(r"\d{1,20}", run_id) or os.environ.get("GITHUB_RUN_ATTEMPT") != "1":
                raise ValueError("Paid recovery requires an original workflow dispatch")
            trial.require_source(db, job, hashlib.sha256(source).hexdigest(), now=datetime.now(UTC))
            private_prefix = f"{trial.owner_id}/phase105-comparisons/{run_id}"
            quality_financials = quality.run(private_prefix, progress)
            progress("quality_credit_reconciled", quality_financials)
    verification = verify_guideline(
        marked, normalized, visual, load_crop=crop_bytes.__getitem__,
        verifier=verification_callback, cached=stored["guideline_verification"],
        checkpoint=verification_checkpoint, editor=quality.apply if quality else None, **verify_caps,
    )
    if prior_quality and any(
        row["accepted"] and not verification["items"][key]["accepted"] for key, row in prior_quality["items"].items()
    ):
        raise ValueError("Cached admission lost a previously approved question")
    if comparison_run:
        if (not all(q["cache_hit"] for q in marking["questions"])
                or set(verification["items"]) != set(stored["guideline_verification"]["items"])):
            raise ValueError("Saved comparison replay changed a material checkpoint identity")
        if any(previous["accepted"] and not verification["items"][key]["accepted"]
               for key, previous in stored["guideline_verification"]["items"].items()):
            raise ValueError("Saved comparison replay lost a previously admitted item")
    semantic = interpret_semantics(marked, classifier=semantic_callback)
    canonical, validation, _ = build_canonical_memo(job, ingestion, normalized, marked, semantic, source)
    if targeted:
        db.upload_json(BUCKET, f"{private_prefix}/canonical.json", canonical, upsert=False)
        db.upload_json(BUCKET, f"{private_prefix}/validation.json", validation, upsert=False)
        if canonical["status"] == "render_ready" and validation["passed"]:
            progress("private_render")
            output = _render_private(db, private_prefix, canonical, source, crops)
    if quality_mode in {"quality_recovery", "quality_cached", "quality_followup", "quality_followup_cached"}:
        db.upload_json(BUCKET, f"{private_prefix}/verification.json", verification, upsert=False)
        db.upload_json(BUCKET, f"{private_prefix}/canonical.json", canonical, upsert=False)
        db.upload_json(BUCKET, f"{private_prefix}/validation.json", validation, upsert=False)
        if canonical["status"] == "render_ready" and validation["passed"]:
            progress("private_render")
            output = _render_private(db, private_prefix, canonical, source, crops)
    elif comparison_run and not quality_mode:
        run_id = os.environ["GITHUB_RUN_ID"]
        if not re.fullmatch(r"\d{1,20}", run_id):
            raise ValueError("Invalid private replay run")
        private_prefix = f"{trial.owner_id}/phase104-comparisons/{run_id}"
        db.upload_json(BUCKET, f"{private_prefix}/canonical.json", canonical, upsert=False)
        db.upload_json(BUCKET, f"{private_prefix}/validation.json", validation, upsert=False)
        db.upload_json(BUCKET, f"{private_prefix}/verification.json", verification, upsert=False)
    progress("reconcile")
    ledger = reconcile_ledger(db)
    followup_audit = {}
    if quality_mode == "quality_audit" or quality_mode in followup_modes:
        from .phase106_recovery import artifact_identity, financial_inventory, onboarding_inventory, saved_gap_report

        finance = financial_inventory(db)
        gaps = saved_gap_report(quality, verification)
        progress("phase106_financial_inventory", finance)
        progress("phase106_saved_gaps", {"items": gaps})
        if quality_mode != "quality_followup":
            progress("phase106_amanda_verification")
            progress("phase106_amanda_artifact_identity", artifact_identity(db))
            progress("phase106_onboarding", onboarding_inventory(db))
        followup_audit = {"source_proof_gaps": gaps, "credit_inventory": finance}
    cumulative_nusd = ledger["priced_nusd"]
    worst_nusd = ledger["supervised_worst_case_nusd"]
    if quality_financials:
        cumulative_nusd = quality_financials["cumulative_priced_nusd"]
        worst_nusd = quality_financials["worst_cumulative_nusd"]
    elif prior_quality:
        from .phase105_credit import EXTENSION_COUNT, REQUEST_CEILING_NUSD, extension_usage

        extension = extension_usage(db)
        cumulative_nusd += extension["priced_nusd"]
        worst_nusd += EXTENSION_COUNT * REQUEST_CEILING_NUSD
        if quality_mode == "quality_followup_cached":
            from .phase106_recovery import FOLLOWUP_CEILING_NUSD, FOLLOWUP_COUNT, followup_usage

            cumulative_nusd += followup_usage(db)["priced_nusd"]
            worst_nusd += FOLLOWUP_COUNT * FOLLOWUP_CEILING_NUSD
    if db.get_job(job_id) != job or _count_corrections(db, job_id):
        raise ValueError("Live state changed during replay")
    observations = []
    checked = {entry["question_id"]: entry for entry in verification["items"].values()}
    for q in marked["questions"]:
        if q.get("context_only"):
            continue
        evid = q.get("visual_evidence") or []
        evidence_kinds = Counter(item["kind"] for item in evid)
        observation = {
            "question": q["question_id"],
            "has_allocation": type(q.get("printed_marks")) is int,
            "evidence": dict(evidence_kinds),
            "figures": len(q.get("spatial_visual_groups") or []),
            "source_marks": q.get("computed_shorthand_marks") or 0,
        }
        if entry := checked.get(q["question_id"]):
            observation["verification"] = entry["admission"]["rejection_reasons"]
        observations.append(observation)
    return {
        "storage_files_read": len(stored) + 2,
        "original_marking_items": len(stored["marking_interpretation"]["questions"]),
        "original_marking_questions": sorted({entry["question_id"] for entry in stored["structure"]["questions"]
                                              if entry.get("marking_interpretation")}),
        "original_total": stored["canonical"]["totals"]["computed"],
        "provider_response_count": len(saved["coordinate_responses"]),
        "checkpoint_response_count": len(stored["visual/evidence.checkpoint"]["coordinate_responses"]),
        **(visual.get("document_map_replay") or {}),
        "structure": structure_summary,
        "replay_status": canonical["status"],
        "computed_total": canonical["totals"]["computed"],
        "validation_issues": validation["issue_count"],
        "marking": marking["summary"],
        "verification": verification["summary"],
        "observations": observations,
        "exception_categories": dict(Counter(e["category"] for e in canonical["exceptions"])),
        "new_inference_requests": quality_financials["requests"] if quality_financials else
        ledger["trial_reservations"] - original_ledger["trial_reservations"],
        "new_input_tokens": quality_financials["input_tokens"] if quality_financials else
        ledger["trial_input_tokens"] - original_ledger["trial_input_tokens"],
        "new_output_tokens": quality_financials["output_tokens"] if quality_financials else
        ledger["trial_output_tokens"] - original_ledger["trial_output_tokens"],
        "new_priced_nusd": quality_financials["new_priced_nusd"] if quality_financials else
        ledger["trial_priced_nusd"] - original_ledger["trial_priced_nusd"],
        "requested_by_stage": dict(started_counts),
        "request_plan": request_plan,
        "saved_marking_packets_reused": sum(q["cache_hit"] for q in marking["questions"]),
        "saved_verification_packets_reused": len(verification["items"]) if comparison_run else 0,
        "unverified_repair_packets": _repair_packet_inventory(stored["guideline_verification"]) if comparison_run else [],
        "private_render": output,
        "remaining_review": sorted({(e["category"], str(identifier))
                                    for e in canonical["exceptions"] for identifier in e["affected_ids"] or ["document"]}),
        "trial_active": trial.not_before <= datetime.now(UTC) <= trial.expires_at,
        "available_trial_slots": ledger["available_trial_slots"],
        "priced_nusd": cumulative_nusd,
        "supervised_worst_case_nusd": worst_nusd,
        "live_job_unchanged": True,
        **followup_audit,
        **({
            "replay_seconds": round(time.monotonic() - started, 2),
            "quality_financials": quality_financials,
            "quality_items": quality.outcomes(verification),
            "saved_editor_responses_reused": len(quality.results) if prior_quality else 0,
        } if quality else {}),
    }


def main() -> int:
    step = "initialise"

    def progress(stage: str, details=None):
        nonlocal step
        step = stage
        print("Phase 10.3 " + stage + (" " + json.dumps(details, sort_keys=True) if details else ""), flush=True)

    try:
        trial = LunaTrial.parse(os.environ.get(AUTHORIZATION_ENV, ""))
        db = SupabaseRest()
        mode = os.environ.get("PHASE103_MODE")
        if mode == "checkpoint_audit":
            progress("checkpoint_audit")
            report = inspect_comparison(db, trial, os.environ.get("PHASE103_SOURCE_RUN", ""))
        elif mode in {"primary_plan", "primary_representative", "authoring_plan", "authoring", "authoring_recheck",
                      "convert_plan", "convert_batch", "convert_render"}:
            report = replay(db, trial, progress, quality_mode=mode)
        elif mode in {"admission_replay", "quality_plan", "quality_recovery", "quality_cached", "quality_audit",
                      "quality_followup_plan", "quality_followup", "quality_followup_cached"}:
            report = replay(db, trial, progress, comparison_run=os.environ["PHASE103_SOURCE_RUN"],
                            quality_mode=mode if mode.startswith("quality_") else "")
        else:
            report = replay(db, trial, progress, targeted=mode == "targeted")
        progress("report", report)
        return 0
    except Exception as error:
        # Only fixed stage labels and exception types may leave the runner.
        progress("blocked", {"at": step, "type": type(error).__name__})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
