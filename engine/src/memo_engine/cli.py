from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from .ai_router import ProviderError
from .provider_fabric import (
    DEFAULT_ADAPTERS,
    ProviderConfigurationError,
    ProviderFabric,
    default_provider_registry,
    validate_production_provider_configuration,
)
from .http import SupabaseRest
from .openai_adapter import OpenAIInterpreter
from .openai_credit import CreditLedger, MODEL as LUNA_MODEL
from .luna_trial import AUTHORIZATION_ENV, STAFF_TOKEN_ENV, LunaTrial, LunaTrialFailure, StaffLunaSource, archive_previous_visual_attempt, strict_stage
from .ingestion import IngestionError, ingest_bytes, validate_source_path
from .normalization import NormalizationError, normalize_source
from .semantic import build_semantic_plan, interpret_semantics
from .marking_interpretation import interpret_marking
from .guideline_verification import require_complete_admission_cache, verify_guideline
from .structure import extract_structure
from .visual_evidence import (
    VisualProviderDeferred,
    bind_scanned_pdf_evidence,
    extract_visual_evidence,
    fuse_visual_evidence,
    visual_cache_is_complete,
    visual_checkpoint_is_compatible,
)
from .corrections import apply_confirmed_corrections, attach_correction_audit
from .phase7_5 import enrich_structure_phase7_5
from .library import paper_library_summary
from .renderer import (
    RENDERER_VERSION,
    RENDER_PROFILE,
    RenderingError,
    render_outputs,
)
from .canonical import (
    CanonicalizationError,
    _iter_blocks,
    _iter_marks,
    build_canonical_memo,
    validate_canonical,
)

BUCKET = "memo-files"
PHASE85_SOURCE_SHA256 = "a48644bd4b7f959e5f8dab032d1e3e6a1144c29c06a4012177028278ea6d2491"
PHASE85_SAVED_REGIONS = frozenset({
    "internal/visual/regions/page-0001-q1_1.png", "internal/visual/regions/page-0001-q1_2.png",
    "internal/visual/regions/page-0002-q2_1_1.png", "internal/visual/regions/page-0002-q2_1_2.png",
    "internal/visual/regions/page-0002-q2_2.png", "internal/visual/regions/page-0002-q2_3.png",
})


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def fail_processing_job(
    db: SupabaseRest,
    job: dict[str, Any],
    *,
    code: str,
    message: str,
    stage: str,
    diagnostics: dict[str, Any] | None = None,
) -> bool:
    try:
        failed = db.patch_job(
            job["id"],
            "processing",
            {
                "status": "failed_retryable",
                "stage": stage,
                "error_code": code,
                "error_message": message,
                "updated_at": utc_now(),
            },
        )
        payload: dict[str, Any] = {"error_code": code}
        if diagnostics:
            payload["diagnostics"] = diagnostics
        db.add_event(failed, "worker_failed", stage, payload)
        return True
    except Exception:
        return False


def finalize_interrupted_job(job_id: str) -> int:
    """Recover a hosted worker that the outer shell stopped unexpectedly."""
    db = SupabaseRest()
    job = db.get_job(job_id)
    if job.get("status") != "processing":
        print(f"Worker finalizer left terminal job {job_id} unchanged.")
        return 0

    visual = job.get("stage") == "visual_evidence"
    updated = fail_processing_job(
        db,
        job,
        code=("VISUAL_PROCESSING_TIMEOUT" if visual else "WORKER_EXECUTION_TIMEOUT"),
        message=(
            "Visual memo reading took too long and paused safely."
            if visual
            else "Memo processing was interrupted and paused safely."
        ),
        stage=("visual_evidence_failed" if visual else "worker_failed"),
    )
    print(
        f"Worker finalizer {'recovered' if updated else 'did not change'} job {job_id}."
    )
    return 0 if updated else 1


def _semantic_signature(structure: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
    deterministic, candidates = build_semantic_plan(structure)
    result: dict[str, tuple[Any, ...]] = {}
    for item in deterministic + candidates:
        cid = str(item.get("candidate_id"))
        result[cid] = (
            str(item.get("question_id")),
            int(item.get("mark_index") or 0),
            int(item.get("count") or 0),
            item.get("source_shorthand"),
            str(item.get("descriptor") or ""),
            item.get("source_notation"),
            item.get("source_semantic"),
            str(item.get("question_context") or ""),
            json.dumps(item.get("neighboring_marks") or [], sort_keys=True),
            item.get("resolution_method") == "deterministic",
        )
    return result


def _cached_semantic_matches(
    structure: dict[str, Any],
    cached: dict[str, Any],
) -> bool:
    if not isinstance(cached, dict) or cached.get("phase") != "phase4_semantics":
        return False
    expected = _semantic_signature(structure)
    observed: dict[str, tuple[Any, ...]] = {}
    for item in cached.get("deterministic_results", []) + cached.get("ai_results", []):
        try:
            cid = str(item["candidate_id"])
            observed[cid] = (
                str(item["question_id"]),
                int(item["mark_index"]),
                int(item.get("count") or 0),
                item.get("source_shorthand"),
                str(item.get("descriptor") or ""),
                item.get("source_notation"),
                item.get("source_semantic"),
                str(item.get("question_context") or ""),
                json.dumps(item.get("neighboring_marks") or [], sort_keys=True),
                item.get("resolution_method") == "deterministic",
            )
        except Exception:
            return False
    return bool(expected) and expected == observed


def _try_reuse_semantic(
    db: SupabaseRest,
    job: dict[str, Any],
    structure: dict[str, Any],
    source_sha256: str,
) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]], str | None]:
    expected = _semantic_signature(structure)
    reusable_ai: dict[str, dict[str, Any]] = {}
    partial_source_job_id: str | None = None

    # Revalidation writes a new structure/semantic artifact under the same job.
    # Inspect that job's previous semantic artifact first, then fall back to
    # other jobs with the identical immutable source hash.
    candidate_jobs = [{"id": job["id"]}, *db.find_reusable_semantic_jobs(
        user_id=str(job["user_id"]),
        source_sha256=source_sha256,
        exclude_job_id=str(job["id"]),
    )]
    for candidate_job in candidate_jobs:
        source_job_id = str(candidate_job.get("id") or "")
        if not source_job_id:
            continue
        path = f"{job['user_id']}/{source_job_id}/internal/semantic.json"
        try:
            cached = db.download_json(BUCKET, path)
        except Exception:
            continue
        if not isinstance(cached, dict) or cached.get("phase") != "phase4_semantics":
            continue

        if _cached_semantic_matches(structure, cached):
            reused = dict(cached)
            reused["job_id"] = job["id"]
            reused["interpreter_runs"] = []
            reused["cache"] = {
                "reused": True,
                "mode": "exact",
                "source_job_id": source_job_id,
                "source_sha256": source_sha256,
            }
            summary = dict(reused.get("summary") or {})
            summary["interpreter_run_count"] = 0
            summary["ai_cache_reused_count"] = len(reused.get("ai_results", []))
            reused["summary"] = summary
            return reused, source_job_id, [], None

        for item in cached.get("ai_results", []):
            try:
                cid = str(item["candidate_id"])
                signature = (
                    str(item["question_id"]),
                    int(item["mark_index"]),
                    int(item.get("count") or 0),
                    item.get("source_shorthand"),
                    str(item.get("descriptor") or ""),
                    item.get("source_notation"),
                    item.get("source_semantic"),
                    str(item.get("question_context") or ""),
                    json.dumps(item.get("neighboring_marks") or [], sort_keys=True),
                    False,
                )
            except Exception:
                continue
            if cid not in expected:
                continue
            expected_signature = expected[cid]
            # v4.8 artifacts did not persist notation/semantic context. They may
            # warm the v4.9 cache only when the durable mark identity is exact;
            # new artifacts compare the additional fields as well.
            if expected_signature[:5] != signature[:5] or expected_signature[-1] is not False:
                continue
            if signature[5] is not None and expected_signature[5] != signature[5]:
                continue
            if signature[6] is not None and expected_signature[6] != signature[6]:
                continue
            if signature[7] and expected_signature[7] != signature[7]:
                continue
            if signature[8] != "[]" and expected_signature[8] != signature[8]:
                continue
            if item.get("provider_valid") is not True:
                continue
            if item.get("band") != "green":
                continue
            if float(item.get("confidence_score") or 0) < 0.90:
                continue
            if cid not in reusable_ai:
                reusable_ai[cid] = item
                partial_source_job_id = partial_source_job_id or source_job_id

    return None, None, list(reusable_ai.values()), partial_source_job_id


def run_job(job_id: str, *, replay_visual: dict[str, Any] | None = None,
            db: Any = None, admission_replay: bool = False, source_converter: Any = None) -> int:
    if admission_replay and not (replay_visual or {}).get("admission_revalidation"):
        raise ValueError("Admission replay requires its audited saved visual generation")
    db = db or SupabaseRest()
    job = db.get_job(job_id)

    if job["status"] != "dispatched":
        raise RuntimeError(f"Job is not dispatchable from state {job['status']!r}")

    saved_recheck = job.get("stage") in {"phase8_filing_redispatch", "phase6_render_redispatch"}
    started_at = utc_now()
    job = db.patch_job(
        job_id,
        "dispatched",
        {
            "status": "processing",
            "stage": "ingestion",
            "started_at": started_at,
            "completed_at": None,
            "updated_at": started_at,
            "error_code": None,
            "error_message": None,
        },
    )
    db.add_event(job, "worker_started", "ingestion")

    try:
        openai = None
        trial_selected = os.environ.get("MEMO_LUNA_TRIAL_SELECTED") == "true"
        staff_selected = os.environ.get("MEMO_LUNA_STAFF_SELECTED") == "true"
        trial = LunaTrial.parse(os.environ.get(AUTHORIZATION_ENV, "")) if trial_selected else None
        openai_enabled = os.environ.get("MEMO_OPENAI_ENABLED", "").strip().lower() == "true"
        if staff_selected and (trial or not openai_enabled or admission_replay or replay_visual is not None
                               or source_converter is not None):
            raise LunaTrialFailure("STAFF_LUNA_ROUTE_BLOCKED", "The authorised staff conversion route is unavailable.")
        if trial and (not openai_enabled or admission_replay or replay_visual is not None):
            raise LunaTrialFailure("LUNA_TRIAL_ROUTE_BLOCKED", "The authorised Luna route is unavailable for this job.")
        if not trial and not staff_selected and not admission_replay and openai_enabled and source_converter is None:
            openai = OpenAIInterpreter(CreditLedger(db), os.environ, job_id=job_id)
        source_path = validate_source_path(job)
        source_bytes = db.download_object(BUCKET, source_path)

        ingestion = ingest_bytes(job, source_bytes)
        ingestion_path = f"{job['user_id']}/{job['id']}/internal/ingestion.json"
        if not trial:
            db.upload_json(BUCKET, ingestion_path, ingestion)
        source = ingestion["source"]
        if staff_selected:
            from .luna_conversion import SourceGuidelineConverter
            from .rolling_credit import StaffCreditRPC

            if source["detected_kind"] != "pdf":
                raise LunaTrialFailure("STAFF_LUNA_SOURCE_KIND", "The staff Luna route requires a PDF memorandum.")
            staff_credit = strict_stage(
                lambda: StaffCreditRPC(db, os.environ[STAFF_TOKEN_ENV], job_id), "authorization",
            )()
            source_converter = SourceGuidelineConverter(
                job_id=job_id, trial=StaffLunaSource(job["user_id"], job["source_filename"], source["sha256"]),
                credit_db=db, env=os.environ, examples=[], staff_credit=staff_credit, saved_only=saved_recheck,
            )
        if trial and os.environ.get("MEMO_LUNA_SOURCE_CONVERSION") == "true" and source_converter is None:
            from .luna_conversion import SourceGuidelineConverter
            source_converter = SourceGuidelineConverter(
                job_id=job_id, trial=trial, credit_db=db, env=os.environ,
                examples=json.loads(os.environ.get("MEMO_LUNA_STYLE_EXAMPLES", "[]")),
            )
        if source_converter is not None:
            if replay_visual is not None or admission_replay:
                raise ValueError("A source conversion must use the job's own source and saved checkpoints")
            source_converter.require_source(job, source)
            if staff_selected:
                db.add_event(job, "staff_luna_source_bound", "ingestion", {
                    "model": LUNA_MODEL, "provider": "openai", "fallback_enabled": False,
                })
        if trial:
            trial.bind(db, job, source["sha256"], now=dt.datetime.now(dt.UTC))
            archive_previous_visual_attempt(db, job)
            trial_env = {**os.environ, "MEMO_LUNA_BOUND_JOB": job_id, "MEMO_JOB_ID": job_id,
                         "MEMO_VISUAL_PROVIDER_ORDER": "openai", "MEMO_APPROVED_PROVIDERS": "openai"}
            if source_converter is None:
                openai = strict_stage(
                    lambda: OpenAIInterpreter(CreditLedger(db, bound_trial_job_id=job_id), trial_env, job_id=job_id),
                    "authorization",
                )()
            db.add_event(job, "luna_trial_route_bound", "ingestion", {
                "model": LUNA_MODEL, "provider": "openai", "fallback_enabled": False,
            })
            db.upload_json(BUCKET, ingestion_path, ingestion)
        elif openai and (len(source_bytes) != 1_007_519 or source["sha256"] != PHASE85_SOURCE_SHA256):
            raise IngestionError("OPENAI_SOURCE_IDENTITY_MISMATCH", "The verified pilot source changed. Conversion paused before interpretation.")
        marking_interpreter = openai.marking if openai else None
        semantic_classifier = openai.semantic if openai else None
        guideline_verifier = openai.verify_guideline if openai and replay_visual else None
        visual_options = {}
        if trial and source_converter is None:
            marking_interpreter = strict_stage(openai.marking, "marking")
            semantic_classifier = strict_stage(openai.semantic, "semantic")
            guideline_verifier = strict_stage(openai.verify_guideline, "guideline_verification")
            visual_options["provider_fabric"] = ProviderFabric(
                env=trial_env, registry={"openai": default_provider_registry(trial_env)["openai"]},
                adapters={"openai": openai.visual},
            )
        elif openai:
            visual_options = {
                "provider_fabric": ProviderFabric(adapters={**DEFAULT_ADAPTERS, "openai": openai.visual}),
                "required_checkpoint_regions": PHASE85_SAVED_REGIONS,
            }
        job = db.patch_job(
            job_id,
            "processing",
            {
                "stage": "normalization",
                "source_sha256": source["sha256"],
                "source_size_bytes": source["size_bytes"],
                "engine_version": "phase7.5",
                "updated_at": utc_now(),
            },
        )

        normalized = normalize_source(
            job, source_bytes, ingestion, **({"require_pdf_layout": True} if staff_selected else {})
        )
        normalized_path = f"{job['user_id']}/{job['id']}/internal/normalized.json"
        db.upload_json(BUCKET, normalized_path, normalized)

        job = db.patch_job(
            job_id,
            "processing",
            {"stage": "visual_evidence", "updated_at": utc_now()},
        )
        db.add_event(job, "phase2_visual_evidence_started", "visual_evidence")

        visual_path = f"{job['user_id']}/{job['id']}/internal/visual/evidence.json"
        visual_cache_hit = False
        partial_checkpoint_reuse = False
        try:
            cached_visual = db.download_json(BUCKET, visual_path)
        except Exception:
            cached_visual = None
        if replay_visual is not None:
            if (replay_visual.get("job_id") != job_id
                    or not visual_cache_is_complete(replay_visual, source["sha256"])):
                raise RuntimeError("Revalidated checkpoint is not complete or source-bound")
            cached_visual = replay_visual
            db.upload_json(BUCKET, visual_path, replay_visual)
            db.upload_json(BUCKET, f"{job['user_id']}/{job_id}/internal/visual/evidence.checkpoint.json", replay_visual)
            if replay_visual.get("guideline_revalidation"):
                db.add_event(job, "guideline_revalidation_visual_reused", "visual_evidence", {
                    "reused_regions": sum(run.get("success") is True for run in replay_visual["runs"]),
                    "new_visual_extraction_calls": 0,
                })
            else:
                db.add_event(job, "marking_revalidation_visual_complete" if replay_visual.get("marking_revalidation") else "coordinate_revalidation_visual_complete", "visual_evidence",
                             replay_visual.get("marking_revalidation") or replay_visual["coordinate_revalidation"])
        if source_converter is not None:
            if not normalized.get("content", {}).get("document_map"):
                raise LunaTrialFailure("LUNA_SOURCE_REGIONS_REQUIRED", "This source has no verified question regions.", "visual")
            visual = {"job_id": job_id, "source_sha256": source["sha256"], "assets": [], "runs": [],
                      "evidence": [], "mark_changes": [], "exceptions": [], "summary": {},
                      "provider_state": {"status": "source_regions_prepared"}}
        elif visual_cache_is_complete(cached_visual, source["sha256"]):
            visual = cached_visual
            visual_artifacts: list[dict[str, Any]] = []
            visual_cache_hit = True
        else:
            checkpoint_path = (
                f"{job['user_id']}/{job['id']}/internal/visual/evidence.checkpoint.json"
            )
            if visual_checkpoint_is_compatible(cached_visual, source["sha256"]):
                visual_checkpoint_record = cached_visual
            else:
                try:
                    visual_checkpoint_record = db.download_json(BUCKET, checkpoint_path)
                except Exception:
                    visual_checkpoint_record = None
            partial_checkpoint_reuse = visual_checkpoint_is_compatible(
                visual_checkpoint_record, source["sha256"]
            ) and any(
                item.get("success") is True
                for item in (visual_checkpoint_record.get("runs") or [])
                if isinstance(item, dict)
            )

            def visual_progress(payload: dict[str, Any]) -> None:
                nonlocal job
                job = db.patch_job(
                    job_id,
                    "processing",
                    {"stage": "visual_evidence", "updated_at": utc_now()},
                )
                db.add_event(
                    job,
                    "phase2_visual_region_progress",
                    "visual_evidence",
                    payload,
                )

            def visual_checkpoint(
                partial: dict[str, Any], artifact: dict[str, Any]
            ) -> None:
                db.upload_object(
                    BUCKET,
                    f"{job['user_id']}/{job['id']}/{artifact['path']}",
                    artifact["data"],
                    content_type=artifact["content_type"],
                )
                db.upload_json(BUCKET, checkpoint_path, partial)

            visual, visual_artifacts = extract_visual_evidence(
                source_bytes,
                normalized,
                progress_callback=visual_progress,
                checkpoint_callback=visual_checkpoint,
                checkpoint_record=visual_checkpoint_record,
                **visual_options,
            )
            for artifact in visual_artifacts:
                db.upload_object(
                    BUCKET,
                    f"{job['user_id']}/{job['id']}/{artifact['path']}",
                    artifact["data"],
                    content_type=artifact["content_type"],
                )
            db.upload_json(BUCKET, visual_path, visual)

        if normalized.get("content", {}).get("document_map"):
            visual, focused_artifacts = bind_scanned_pdf_evidence(source_bytes, normalized, visual)
            for artifact in focused_artifacts:
                db.upload_object(
                    BUCKET, f"{job['user_id']}/{job['id']}/{artifact['path']}",
                    artifact["data"], content_type=artifact["content_type"],
                )
            db.upload_json(BUCKET, visual_path, visual)

        visual_summary = visual.get("summary", {})
        if visual_summary.get("infrastructure_deferred"):
            provider_state = visual.get("provider_state") or {}
            circuit = (provider_state.get("circuits") or [{}])[0]
            if trial:
                raise LunaTrialFailure(str(circuit.get("reason") or "OPENAI_VISUAL_UNAVAILABLE"),
                                       "Luna visual processing could not complete. No fallback ran.", "visual")
            raise VisualProviderDeferred(
                str(circuit.get("reason") or "VISUAL_PROVIDER_UNAVAILABLE"),
                (
                    "Visual memo processing paused because the configured provider "
                    "is temporarily unavailable. Retry the conversion later."
                    if provider_state.get("status") != "configuration_failed"
                    else "Visual memo processing cannot continue until the provider configuration is corrected."
                ),
                {
                    "provider": circuit.get("provider"),
                    "category": circuit.get("category"),
                    "retry_after_seconds": circuit.get("retry_after_seconds"),
                    "unprocessed_count": visual_summary.get("unprocessed_count", 0),
                    "reused_success_count": visual_summary.get("reused_success_count", 0),
                    "new_success_count": visual_summary.get("new_success_count", 0),
                },
            )
        if trial and visual_summary.get("content_failure_count"):
            raise LunaTrialFailure("OPENAI_VISUAL_RESPONSE_FAILED",
                                   "Luna did not return usable visual responses for every attempted region.", "visual")
        db.add_event(
            job,
            "phase2_visual_evidence_complete",
            "visual_evidence",
            {
                "visual_path": visual_path,
                "pages_screened": visual_summary.get("pages_screened", 0),
                "pages_flagged": visual_summary.get("pages_flagged", 0),
                "regions_rendered": visual_summary.get("regions_rendered", 0),
                "vision_calls": visual_summary.get("vision_calls", 0),
                "vision_model": (
                    visual.get("runs", [{}])[0].get("model")
                    if visual.get("runs") else None
                ),
                "image_count": visual_summary.get("image_count", 0),
                "success_count": visual_summary.get("success_count", 0),
                "failure_count": visual_summary.get("failure_count", 0),
                "cache_hit": visual_cache_hit,
                "full_cache_hit": visual_cache_hit,
                "partial_checkpoint_reuse": partial_checkpoint_reuse,
                "reused_success_count": visual_summary.get("reused_success_count", 0),
                "retried_region_count": visual_summary.get("retried_region_count", 0),
                "new_success_count": visual_summary.get("new_success_count", 0),
                "new_failure_count": visual_summary.get("new_failure_count", 0),
                "unprocessed_count": visual_summary.get("unprocessed_count", 0),
                "page_budget_fallback_count": visual_summary.get("page_budget_fallback_count", 0),
            },
        )

        job = db.patch_job(
            job_id,
            "processing",
            {"stage": "structure", "updated_at": utc_now()},
        )
        structure = fuse_visual_evidence(
            enrich_structure_phase7_5(
                extract_structure(normalized), normalized
            ),
            visual,
        )
        if source_converter is not None:
            prefix = f"{job['user_id']}/{job_id}"

            def saved_record(key):
                try:
                    return db.download_json(BUCKET, f"{prefix}/internal/source-guidelines/{key}.json")
                except RuntimeError as exc:
                    if getattr(exc.__cause__, "code", None) in {400, 404} and "not found" in str(exc).lower():
                        return None
                    raise

            def retain_record(key, value):
                existing = saved_record(key)
                if existing is None:
                    db.upload_json(BUCKET, f"{prefix}/internal/source-guidelines/{key}.json", value, upsert=False)
                elif existing != value:
                    raise ValueError("A saved source interpretation record would change")

            structure, source_admission = strict_stage(source_converter.convert, "source_guidelines")(
                structure, normalized, visual,
                load_crop=lambda ref: db.download_object(BUCKET, f"{prefix}/{ref}"), load=saved_record, save=retain_record,
                source=source_bytes, store_crop=lambda ref, image: db.upload_object(
                    BUCKET, f"{prefix}/{ref}", image, content_type="image/png"),
            )
            db.add_event(job, "luna_source_guidelines_complete", "structure", {
                "verified_items": sum(item["admitted"] for item in source_admission.values()),
                "considered_items": len(source_admission),
                **({"saved_responses_reused": source_converter.reused_requests,
                    "new_inference_requests": 0} if saved_recheck and staff_selected else {}),
            })
        elif visual.get("evidence"):
            marking_path=f"{job['user_id']}/{job_id}/internal/marking_interpretation.json"
            try:
                cached_marking=db.download_json(BUCKET,marking_path)
            except Exception:
                cached_marking=None
            structure, marking = interpret_marking(
                structure, normalized, visual,
                interpreter=marking_interpreter,
                classifier=semantic_classifier,
                cached=cached_marking,
                progress=lambda artifact: db.upload_json(BUCKET,marking_path,artifact),
            )
            db.upload_json(BUCKET,marking_path,marking)
            db.add_event(job,"marking_interpretation_complete","structure",marking["summary"])
            if trial or visual.get("guideline_revalidation"):
                prefix = f"{job['user_id']}/{job_id}"
                verification_path = f"{prefix}/internal/guideline_verification.json"
                try:
                    cached_verification = db.download_json(BUCKET, verification_path)
                except Exception:
                    cached_verification = None
                verification = verify_guideline(
                    structure, normalized, visual,
                    load_crop=lambda ref: db.download_object(BUCKET, f"{prefix}/{ref}"),
                    verifier=guideline_verifier,
                    cached=cached_verification,
                    checkpoint=lambda record: db.upload_json(BUCKET, verification_path, record),
                )
                if admission_replay:
                    require_complete_admission_cache(cached_verification, verification)
                db.upload_json(BUCKET, verification_path, verification)
                db.add_event(job, "guideline_verification_complete", "structure", verification["summary"])
        pending_numbering: list[dict] = []
        if visual.get("reference_revalidation"):
            from .reference_replay import apply_reference_results, load_trial
            reference = apply_reference_results(
                structure, load_trial(db, job, source_bytes), pending_numbering=pending_numbering,
            )
            db.add_event(job, "reference_guideline_replay_complete", "structure", reference)
        confirmed_corrections = db.get_confirmed_corrections(job_id)
        applied_corrections: list[dict[str, Any]] = []
        correction_application_issues: list[dict[str, Any]] = []

        if confirmed_corrections:
            structure, applied_corrections, correction_application_issues = (
                apply_confirmed_corrections(
                    structure,
                    normalized,
                    confirmed_corrections,
                    visual,
                )
            )

            if pending_numbering:
                from .reference_replay import apply_renumbered_reference_results
                admitted = apply_renumbered_reference_results(structure, pending_numbering, applied_corrections)
                if admitted:
                    db.add_event(job, "reference_guideline_numbering_resolved", "structure", {"verified_questions": admitted})

            unapplied_ids = {row["id"] for row in confirmed_corrections if not row.get("applied_at")}
            newly_applied = [item["correction_id"] for item in applied_corrections
                             if item["correction_id"] in unapplied_ids]
            if newly_applied:
                db.mark_corrections_applied(
                    newly_applied, utc_now(),
                )

            db.add_event(
                job,
                "phase7_corrections_applied",
                "structure",
                {
                    "confirmed_count": len(confirmed_corrections),
                    "effective_count": structure["correction_overlay"]["effective_count"],
                    "superseded_count": structure["correction_overlay"]["superseded_count"],
                    "history": structure["correction_overlay"]["history"],
                    "applied_count": len(applied_corrections),
                    "application_issue_count": len(correction_application_issues),
                    "applied": applied_corrections,
                },
            )

        structure_path = f"{job['user_id']}/{job['id']}/internal/structure.json"
        db.upload_json(BUCKET, structure_path, structure)

        if confirmed_corrections:
            from .post_correction_review import reconcile_post_correction_review
            reconcile_post_correction_review(structure, normalized, confirmed_corrections)
        structural_exceptions = structure["exceptions"]

        job = db.patch_job(
            job_id,
            "processing",
            {"stage": "semantic_interpretation", "updated_at": utc_now()},
        )

        if admission_replay:
            if build_semantic_plan(structure)[1]:
                raise ValueError("Admission replay would require fresh semantic interpretation")
            semantic, semantic_cache_job_id, reusable_ai_results, partial_cache_job_id = None, None, [], None
        elif trial or source_converter is not None:
            # A fresh trial measures only its own admitted observations.
            semantic, semantic_cache_job_id, reusable_ai_results, partial_cache_job_id = None, None, [], None
        else:
            (
                semantic,
                semantic_cache_job_id,
                reusable_ai_results,
                partial_cache_job_id,
            ) = _try_reuse_semantic(db, job, structure, source["sha256"])

        if source_converter is not None and build_semantic_plan(structure)[1]:
            raise LunaTrialFailure("LUNA_SOURCE_SEMANTICS_UNVERIFIED", "Some source marking criteria could not be verified.", "source_guidelines")
        if semantic is None:
            semantic = interpret_semantics(
                structure,
                reusable_ai_results=reusable_ai_results,
                **({"classifier": semantic_classifier} if semantic_classifier else {}),
            )
            if reusable_ai_results:
                db.add_event(
                    job,
                    "phase4_semantic_cache_hit",
                    "semantic_interpretation",
                    {
                        "mode": "partial",
                        "source_job_id": partial_cache_job_id,
                        "source_sha256": source["sha256"],
                        "reused_ai_candidate_count": len(reusable_ai_results),
                        "candidate_count": semantic.get("summary", {}).get(
                            "ai_candidate_count"
                        ),
                    },
                )
        else:
            db.add_event(
                job,
                "phase4_semantic_cache_hit",
                "semantic_interpretation",
                {
                    "mode": "exact",
                    "source_job_id": semantic_cache_job_id,
                    "source_sha256": source["sha256"],
                    "reused_ai_candidate_count": semantic.get("summary", {}).get(
                        "ai_cache_reused_count",
                        semantic.get("summary", {}).get("ai_candidate_count"),
                    ),
                    "candidate_count": semantic.get("summary", {}).get(
                        "ai_candidate_count"
                    ),
                },
            )

        semantic_path = f"{job['user_id']}/{job['id']}/internal/semantic.json"
        db.upload_json(BUCKET, semantic_path, semantic)

        semantic_exceptions = semantic["exceptions"]

        for run in semantic["interpreter_runs"]:
            db.add_event(
                job,
                "phase4_interpreter_run",
                "semantic_interpretation",
                {
                    "provider": run["provider"],
                    "model": run["model"],
                    "candidate_count": run["candidate_count"],
                    "prompt_tokens": run["prompt_tokens"],
                    "output_tokens": run["output_tokens"],
                    "total_tokens": run["total_tokens"],
                    "elapsed_ms": run["elapsed_ms"],
                    "privacy_mode": semantic["privacy_mode"],
                },
            )

        summary = semantic["summary"]
        semantic_review_required = bool(
            structural_exceptions or semantic_exceptions
        )

        # Preserve the Phase 4 component audit inside the Phase 5 pipeline.
        db.add_event(
            job,
            "phase4_semantic_complete",
            "semantic_interpretation",
            {
                "semantic_path": semantic_path,
                "structure_path": structure_path,
                "structural_exception_count": len(structural_exceptions),
                "semantic_exception_count": len(semantic_exceptions),
                "mark_points_total": summary["mark_points_total"],
                "deterministic_count": summary["deterministic_count"],
                "ai_candidate_count": summary["ai_candidate_count"],
                "ai_resolved_green_count": summary["ai_resolved_green_count"],
                "interpreter_run_count": summary["interpreter_run_count"],
                "semantic_cache_hit": (
                    semantic_cache_job_id is not None or bool(reusable_ai_results)
                ),
                "semantic_cache_mode": (
                    "exact" if semantic_cache_job_id is not None
                    else ("partial" if reusable_ai_results else "none")
                ),
                "ai_cache_reused_count": int(
                    summary.get("ai_cache_reused_count") or 0
                ),
                "review_required": semantic_review_required,
            },
        )

        job = db.patch_job(
            job_id,
            "processing",
            {
                "stage": "canonicalization",
                "engine_version": "phase7.5",
                "updated_at": utc_now(),
            },
        )

        canonical, validation, canonical_exceptions = build_canonical_memo(
            job,
            ingestion,
            normalized,
            structure,
            semantic,
            source_bytes,
        )
        if confirmed_corrections:
            attach_correction_audit(
                canonical, confirmed_corrections, structure["correction_overlay"],
            )
            validation = validate_canonical(canonical)
        if trial or visual.get("guideline_revalidation"):
            mathematics = validation["mathematical_consistency"]
            db.add_event(job, "guideline_mathematics_summary", "phase5_canonicalized", {
                "checked_expressions": mathematics["checked_expression_count"],
                "conflicts": mathematics["conflict_count"], "counts": mathematics["counts"],
            })

        canonical_path = (
            f"{job['user_id']}/{job['id']}/internal/canonical.json"
        )
        validation_path = (
            f"{job['user_id']}/{job['id']}/internal/validation.json"
        )
        db.upload_json(BUCKET, canonical_path, canonical)
        db.upload_json(BUCKET, validation_path, validation)
        db.upsert_paper_library_summary(paper_library_summary(job, canonical))

        # Publish a complete replacement review generation only after every
        # validation stage has computed successfully. The REST client inserts
        # the new rows before superseding the prior active generation, so a
        # failed computation or insert preserves the last usable review state.
        generation_exceptions = [
            *structural_exceptions,
            *semantic_exceptions,
            *canonical_exceptions,
        ]
        db.replace_unresolved_exception_generation(job, generation_exceptions)

        math_block_count = sum(
            1
            for question in canonical.get("questions", [])
            for block in _iter_blocks(question.get("items", []))
            if block.get("type") == "math"
        )
        marking_point_count = sum(
            1
            for question in canonical.get("questions", [])
            for _ in _iter_marks(question.get("items", []))
        )

        render_ready = (
            canonical.get("status") == "render_ready"
            and bool(validation.get("handoff_ready"))
        )
        review_required = not render_ready

        if confirmed_corrections:
            db.add_event(
                job,
                "phase7_revalidation_complete",
                "phase7_revalidation",
                {
                    "confirmed_correction_count": len(confirmed_corrections),
                    "applied_correction_count": len(applied_corrections),
                    "application_issue_count": len(correction_application_issues),
                    "computed_total": canonical.get("totals", {}).get("computed"),
                    "canonical_status": canonical.get("status"),
                    "validation_passed": bool(validation.get("passed")),
                    "remaining_review_required": review_required,
                },
            )

        if review_required:
            final_status = "needs_review"
            metadata_review = next(
                (
                    item for item in canonical_exceptions
                    if item.get("category") == "missing_document_metadata"
                ),
                None,
            )
            if metadata_review:
                final_stage = "phase8_1b_metadata_review"
                error_code = "PHASE81B_METADATA_REQUIRED"
                error_message = (
                    "Document details require a teacher decision before final rendering."
                )
            elif confirmed_corrections:
                final_stage = "phase7_review"
                error_code = "PHASE7_REVIEW_REQUIRED"
                error_message = (
                    "Confirmed correction overlays were applied and revalidated, "
                    "but additional deterministic or evidence-linked exceptions "
                    "still require teacher review."
                )
            else:
                final_stage = "phase5_canonicalized"
                error_code = "PHASE5_REVIEW_REQUIRED"
                error_message = (
                    "Canonical mathematics and interpretation-schema assembly "
                    "completed, but deterministic or evidence-linked exceptions "
                    "require teacher review."
                )

            job = db.patch_job(
                job_id,
                "processing",
                {
                    "status": final_status,
                    "stage": final_stage,
                    "review_required": True,
                    "engine_version": "phase7.5",
                    "error_code": error_code,
                    "error_message": error_message,
                    "updated_at": utc_now(),
                },
            )
            db.upsert_paper_library_summary(paper_library_summary(job, canonical))

            db.add_event(
                job,
                "phase5_canonical_complete",
                final_stage,
                {
                    "canonical_path": canonical_path,
                    "validation_path": validation_path,
                    "canonical_status": canonical.get("status"),
                    "question_count": len(canonical.get("questions", [])),
                    "math_block_count": math_block_count,
                    "marking_point_count": marking_point_count,
                    "computed_total": canonical.get("totals", {}).get("computed"),
                    "observed_total": canonical.get("totals", {}).get("observed"),
                    "new_exception_count": len(canonical_exceptions),
                    "total_exception_count": len(canonical.get("exceptions", [])),
                    "validation_passed": bool(validation.get("passed")),
                    "core_invariants_passed": bool(
                        validation.get("core_invariants_passed")
                    ),
                    "validation_issue_count": int(
                        validation.get("issue_count") or 0
                    ),
                    "render_ready": False,
                    "review_required": True,
                    "confirmed_correction_count": len(confirmed_corrections),
                    "applied_correction_count": len(applied_corrections),
                },
            )

            print(
                "Phase 6 stopped safely before rendering "
                f"for job {job_id}: canonical_status={canonical.get('status')}, "
                f"phase5_exceptions={len(canonical_exceptions)}"
            )
            return 0

        # Record the successful Phase 5 handoff before entering deterministic
        # rendering. This is an audit boundary, not a terminal job state.
        db.add_event(
            job,
            "phase5_canonical_complete",
            "phase5_render_ready",
            {
                "canonical_path": canonical_path,
                "validation_path": validation_path,
                "canonical_status": canonical.get("status"),
                "question_count": len(canonical.get("questions", [])),
                "math_block_count": math_block_count,
                "marking_point_count": marking_point_count,
                "computed_total": canonical.get("totals", {}).get("computed"),
                "observed_total": canonical.get("totals", {}).get("observed"),
                "new_exception_count": len(canonical_exceptions),
                "total_exception_count": len(canonical.get("exceptions", [])),
                "validation_passed": bool(validation.get("passed")),
                "core_invariants_passed": bool(
                    validation.get("core_invariants_passed")
                ),
                "validation_issue_count": int(
                    validation.get("issue_count") or 0
                ),
                "render_ready": True,
                "review_required": False,
                "confirmed_correction_count": len(confirmed_corrections),
                "applied_correction_count": len(applied_corrections),
            },
        )

        job = db.patch_job(
            job_id,
            "processing",
            {
                "stage": "rendering",
                "review_required": False,
                "engine_version": "phase7.5",
                "error_code": None,
                "error_message": None,
                "updated_at": utc_now(),
            },
        )
        db.upsert_paper_library_summary(paper_library_summary(job, canonical))

        output_docx_path = f"{job['user_id']}/{job['id']}/output/memo.docx"
        output_pdf_path = f"{job['user_id']}/{job['id']}/output/memo.pdf"
        render_validation_path = (
            f"{job['user_id']}/{job['id']}/internal/render_validation.json"
        )
        supplemental_assets: dict[str, tuple[bytes, str]] = {}
        for asset in canonical.get("source", {}).get("assets", []):
            storage_path = str(asset.get("storage_path") or "")
            asset_id = str(asset.get("asset_id") or "")
            if not storage_path:
                continue
            if (
                not asset_id
                or not storage_path.startswith("internal/visual/")
                or ".." in storage_path.split("/")
            ):
                raise RenderingError(
                    "RENDER_ASSET_PATH_INVALID",
                    "A canonical visual asset path is invalid.",
                )
            data = db.download_object(
                BUCKET,
                f"{job['user_id']}/{job['id']}/{storage_path}",
            )
            supplemental_assets[asset_id] = (
                data,
                str(asset.get("mime_type") or "image/png"),
            )

        with tempfile.TemporaryDirectory(prefix=f"pbhs-render-{job_id}-") as td:
            td_path = Path(td)
            try:
                rendered = render_outputs(
                    canonical,
                    source_bytes,
                    td_path,
                    supplemental_assets=supplemental_assets,
                )
            except RenderingError as exc:
                diagnostic_docx = td_path / "memo.docx"
                if diagnostic_docx.exists() and diagnostic_docx.stat().st_size:
                    try:
                        db.upload_object(
                            BUCKET,
                            output_docx_path,
                            diagnostic_docx.read_bytes(),
                            content_type=(
                                "application/vnd.openxmlformats-officedocument."
                                "wordprocessingml.document"
                            ),
                        )
                    except Exception:
                        pass
                db.add_exceptions(
                    job,
                    [{
                        "level": "red",
                        "category": "rendering_failure",
                        "affected_id": None,
                        "message": exc.public_message,
                        "suggestions": [],
                    }],
                )
                raise

            docx_bytes = Path(rendered["docx_path"]).read_bytes()
            pdf_bytes = Path(rendered["pdf_path"]).read_bytes()
            docx_sha = hashlib.sha256(docx_bytes).hexdigest()
            pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

            db.upload_object(
                BUCKET,
                output_docx_path,
                docx_bytes,
                content_type=(
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document"
                ),
            )
            db.upload_object(
                BUCKET,
                output_pdf_path,
                pdf_bytes,
                content_type="application/pdf",
            )

            render_validation = {
                "schema_version": "1.0",
                "phase": "phase6_render_validation",
                "job_id": job_id,
                "renderer_version": RENDERER_VERSION,
                "render_profile": RENDER_PROFILE,
                "source_schema_version": canonical.get("schema_version"),
                "canonical_status": canonical.get("status"),
                "page_count": rendered["page_count"],
                "docx": {
                    "path": output_docx_path,
                    "size_bytes": len(docx_bytes),
                    "sha256": docx_sha,
                    "preflight": rendered["docx_preflight"],
                },
                "pdf": {
                    "path": output_pdf_path,
                    "size_bytes": len(pdf_bytes),
                    "sha256": pdf_sha,
                    "preflight": rendered["pdf_preflight"],
                },
                "passed": bool(
                    rendered["docx_preflight"].get("passed")
                    and rendered["pdf_preflight"].get("passed")
                ),
            }
            db.upload_json(BUCKET, render_validation_path, render_validation)

        completed_at = utc_now()
        job = db.patch_job(
            job_id,
            "processing",
            {
                "status": "complete",
                "stage": "complete",
                "review_required": False,
                "engine_version": "phase7.5",
                "error_code": None,
                "error_message": None,
                "completed_at": completed_at,
                "updated_at": completed_at,
            },
        )
        db.upsert_paper_library_summary(paper_library_summary(job, canonical))

        db.add_event(
            job,
            "phase6_render_complete",
            "complete",
            {
                "renderer_version": RENDERER_VERSION,
                "render_profile": RENDER_PROFILE,
                "canonical_path": canonical_path,
                "render_validation_path": render_validation_path,
                "docx_path": output_docx_path,
                "pdf_path": output_pdf_path,
                "docx_sha256": docx_sha,
                "pdf_sha256": pdf_sha,
                "docx_size_bytes": len(docx_bytes),
                "pdf_size_bytes": len(pdf_bytes),
                "page_count": render_validation["page_count"],
                "docx_preflight_passed": bool(
                    render_validation["docx"]["preflight"].get("passed")
                ),
                "pdf_preflight_passed": bool(
                    render_validation["pdf"]["preflight"].get("passed")
                ),
                "computed_total": canonical.get("totals", {}).get("computed"),
            },
        )

        print(
            "Phase 6 deterministic rendering completed "
            f"for job {job_id}: pages={render_validation['page_count']}, "
            f"total={canonical.get('totals', {}).get('computed')}, "
            f"renderer={RENDERER_VERSION}"
        )
        return 0

    except LunaTrialFailure as exc:
        fail_processing_job(
            db, job, code=exc.code, message=exc.public_message, stage="luna_provider_failed",
            diagnostics={"provider": "openai", "trial_stage": exc.stage},
        )
        raise
    except VisualProviderDeferred as exc:
        fail_processing_job(
            db,
            job,
            code=exc.code,
            message=exc.public_message,
            stage="visual_evidence_failed",
            diagnostics=exc.diagnostics,
        )
        raise
    except IngestionError as exc:
        fail_processing_job(
            db, job, code=exc.code, message=exc.public_message, stage="ingestion_failed"
        )
        raise
    except NormalizationError as exc:
        fail_processing_job(
            db, job, code=exc.code, message=exc.public_message, stage="normalization_failed"
        )
        raise
    except RenderingError as exc:
        if exc.details:
            print(
                "Phase 6 rendering diagnostics: "
                + json.dumps(exc.details, sort_keys=True, separators=(",", ":")),
                file=sys.stderr,
            )
        fail_processing_job(
            db,
            job,
            code=f"PHASE6_{exc.code}",
            message=exc.public_message,
            stage="rendering_failed",
            diagnostics=exc.details,
        )
        raise
    except CanonicalizationError as exc:
        fail_processing_job(
            db,
            job,
            code=f"PHASE5_{exc.code}",
            message=exc.public_message,
            stage="canonicalization_failed",
        )
        raise
    except ProviderError as exc:
        fail_processing_job(
            db,
            job,
            code=f"PHASE5_{exc.code}",
            message=exc.public_message,
            stage="semantic_provider_failed",
        )
        raise
    except Exception as exc:
        # Preserve the real hosted failure location for developers while the
        # durable teacher-facing message remains deliberately generic.
        traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
        fail_processing_job(
            db,
            job,
            code="WORKER_INTERNAL_ERROR",
            message="An unexpected error occurred in the hosted memo worker.",
            stage="worker_failed",
        )
        raise


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] == "validate-provider-config":
        try:
            summary = validate_production_provider_configuration()
        except ProviderConfigurationError as exc:
            print(
                f"Provider configuration preflight failed: {exc.code}: "
                f"{exc.public_message}",
                file=sys.stderr,
            )
            return 1
        print("Provider configuration preflight: " + json.dumps(summary, sort_keys=True))
        return 0
    if len(argv) != 3 or argv[1] not in {"run-job", "finalize-interrupted-job"}:
        print(
            "usage: python -m engine.src.memo_engine.cli "
            "validate-provider-config | {run-job|finalize-interrupted-job} <job_id>",
            file=sys.stderr,
        )
        return 2
    if argv[1] == "finalize-interrupted-job":
        return finalize_interrupted_job(argv[2])
    return run_job(argv[2])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
