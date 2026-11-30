"""Scoped follow-up for the private Form 3 recovery."""

from __future__ import annotations

import hashlib
import re
from collections import Counter

from .guideline_editor import _notation_key, equivalent_reading
from .ingestion import validate_source_path
from .openai_credit import BUCKET, PILOT_JOB, reconcile_ledger
from .phase105_credit import APPROVED_UPPER_NUSD, EXTENSION_COUNT, REQUEST_CEILING_NUSD, extension_usage


PHASE105_FINAL_RUN = "46355731987"
FOLLOWUP_COUNT = 7
FOLLOWUP_CEILING_NUSD = 6_000_000
FOLLOWUP_WORST_NUSD = APPROVED_UPPER_NUSD + FOLLOWUP_COUNT * FOLLOWUP_CEILING_NUSD


def financial_inventory(db):
    base, extra = reconcile_ledger(db), extension_usage(db)
    return {
        "cumulative_priced_nusd": base["priced_nusd"] + extra["priced_nusd"],
        "receipt_upper_nusd": base["accounted_upper_nusd"] + extra["accounted_upper_nusd"],
        "uncertain_or_outstanding": base["uncertain_charges"] + extra["uncertain_charges"],
        "base_trial_requests": base["trial_reservations"],
        "phase105_extension_requests": extra["reservations"],
        "policy_worst_nusd": base["supervised_worst_case_nusd"] + EXTENSION_COUNT * REQUEST_CEILING_NUSD,
        "remaining_existing_trial_slots": base["available_trial_slots"],
        "proposed_reservations": FOLLOWUP_COUNT, "proposed_maximum_per_request_nusd": FOLLOWUP_CEILING_NUSD,
        "proposed_policy_worst_nusd": (
            base["supervised_worst_case_nusd"] + EXTENSION_COUNT * REQUEST_CEILING_NUSD
            + FOLLOWUP_COUNT * FOLLOWUP_CEILING_NUSD
        ),
    }


def artifact_identity(db):
    amanda = db.get_job(PILOT_JOB)
    canonical = db.download_json(BUCKET, f"{amanda['user_id']}/{PILOT_JOB}/internal/canonical.json")
    if amanda["status"] != "complete" or canonical["totals"]["computed"] != 50:
        raise ValueError("Completed demonstration job identity changed")
    paths = {"source_pdf": validate_source_path(amanda)}
    for kind in ("docx", "pdf"):
        path = amanda.get(f"{kind}_path")
        if not path or not path.startswith(f"{amanda['user_id']}/{PILOT_JOB}/"):
            raise ValueError("Unknown demonstration output path")
        paths[kind] = path
    return {key: hashlib.sha256(db.download_object(BUCKET, path)).hexdigest() for key, path in paths.items()}


def reading_differences(labels, readings):
    counts = Counter()
    for reading in readings:
        old = labels.get(reading["observation"])
        if old is None:
            counts["unknown_observation"] += 1
            continue
        if equivalent_reading(old, reading):
            continue
        math = tuple(item.get("normalized_math") or item.get("transcription") or "" for item in (old, reading))
        counts["full_reading_differs"] += 1
        counts["math_spelling_matches_with_prose_difference"] += _notation_key(math[0]) == _notation_key(math[1])
        counts["numerical_tokens_differ"] += re.findall(r"\d+", math[0]) != re.findall(r"\d+", math[1])
        counts["diagram_reading_differences"] += old["kind"] == "diagram_entry"
    return {key: value for key, value in counts.items() if value}


def saved_gap_report(quality, verification):
    rows = []
    for key, result in quality.results.items():
        row = verification["items"][key]
        if row["accepted"]:
            continue
        candidate, _, labels, _, _, _ = quality.tasks[key]
        editor = row["editor"]
        rows.append({
            "question": row["question_id"], "decision": result["decision"], "marks": candidate["printed_total"],
            "proof_gaps": editor["rejection_reasons"],
            "reading_differences": reading_differences(labels, result["readings"]),
            "failed_independent_checks": sorted(key for key, passed in result["checks"].items() if not passed),
            "source_or_labels": sum(bool(re.match(r"(?i)^\s*OR\b", obs.get("transcription") or ""))
                                    for obs in candidate["observations"]),
            "explicit_source_awards": sum(point["category"] == "explicit" for point in candidate["criteria"]),
            "proposed_branch_totals": editor["scheme"]["branch_totals"],
            "duplicate_observation_links": sum(len(item["duplicate_links"]) for item in editor["scheme"]["criteria"]),
        })
    return rows
