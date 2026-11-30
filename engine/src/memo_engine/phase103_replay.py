"""Isolated replay of the bound Luna trial. Never updates a memo job."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from .canonical import build_canonical_memo
from .guideline_verification import verify_guideline
from .http import SupabaseRest
from .ingestion import ingest_bytes, validate_source_path
from .luna_trial import AUTHORIZATION_ENV, BINDING_PATH, LunaTrial
from .marking_interpretation import interpret_marking
from .normalization import normalize_source
from .openai_credit import BUCKET, PBHS_URL, reconcile_ledger
from .phase7_5 import enrich_structure_phase7_5
from .semantic import interpret_semantics
from .structure import extract_structure
from .visual_evidence import bind_scanned_pdf_evidence, fuse_visual_evidence, visual_cache_is_complete


def _offline_semantic(*args, **kwargs):
    raise RuntimeError("Offline replay cannot make semantic provider calls")


def _count_corrections(db: SupabaseRest, job_id: str) -> int:
    rows = db._request_json("GET", f"/rest/v1/corrections?job_id=eq.{job_id}&select=id&limit=1")
    return len(rows)


def replay(db: SupabaseRest, trial: LunaTrial, progress) -> dict:
    progress("authorisation")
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
    structure = fuse_visual_evidence(structure, visual)
    progress("marking_replay")
    marked, marking = interpret_marking(
        structure, normalized, visual, cached=stored["marking_interpretation"],
    )
    verification = verify_guideline(
        marked, normalized, visual, load_crop=crop_bytes.__getitem__,
        verifier=None, cached=stored["guideline_verification"],
    )
    semantic = interpret_semantics(marked, classifier=_offline_semantic)
    canonical, validation, _ = build_canonical_memo(job, ingestion, normalized, marked, semantic, source)
    progress("reconcile")
    ledger = reconcile_ledger(db)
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
        "new_inference_requests": 0,
        "trial_active": trial.not_before <= datetime.now(UTC) <= trial.expires_at,
        "available_trial_slots": ledger["available_trial_slots"],
        "priced_nusd": ledger["priced_nusd"],
        "supervised_worst_case_nusd": ledger["supervised_worst_case_nusd"],
        "live_job_unchanged": True,
    }


def main() -> int:
    step = "initialise"

    def progress(stage: str, details=None):
        nonlocal step
        step = stage
        print("Phase 10.3 " + stage + (" " + json.dumps(details, sort_keys=True) if details else ""), flush=True)

    try:
        trial = LunaTrial.parse(os.environ.get(AUTHORIZATION_ENV, ""))
        report = replay(SupabaseRest(), trial, progress)
        progress("report", report)
        return 0
    except Exception as error:
        # Only fixed stage labels and exception types may leave the runner.
        progress("blocked", {"at": step, "type": type(error).__name__})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
