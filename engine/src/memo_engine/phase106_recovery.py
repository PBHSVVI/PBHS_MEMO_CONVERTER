"""Scoped follow-up for the private Form 3 recovery."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime
from threading import Lock

from jsonschema import Draft202012Validator

from .ai_router import ProviderError
from .guideline_editor import _NO_CHANGE, _notation_key, equivalent_reading, question_packet, unchanged_reading
from .ingestion import validate_source_path
from .openai_adapter import complete_guideline_ceiling
from .openai_credit import BUCKET, CUMULATIVE_CEILING_NUSD, LEDGER, MODEL, PILOT_JOB, CreditLedger, Reservation, reconcile_ledger
from .phase105_credit import APPROVED_UPPER_NUSD, EXTENSION_COUNT, REQUEST_CEILING_NUSD, extension_usage


PHASE105_FINAL_RUN = "46355731987"
FOLLOWUP_COUNT = 7
FOLLOWUP_CEILING_NUSD = 6_000_000
FOLLOWUP_WORST_NUSD = APPROVED_UPPER_NUSD + FOLLOWUP_COUNT * FOLLOWUP_CEILING_NUSD
FOLLOWUP_LEDGER = LEDGER + "-extensions/phase106"
FOLLOWUP_START = 224


def financial_inventory(db):
    base, extra = reconcile_ledger(db), extension_usage(db)
    followup = followup_usage(db)
    followup_envelope = FOLLOWUP_COUNT * FOLLOWUP_CEILING_NUSD
    base_policy = base["supervised_worst_case_nusd"] + EXTENSION_COUNT * REQUEST_CEILING_NUSD
    return {
        "cumulative_priced_nusd": base["priced_nusd"] + extra["priced_nusd"] + followup["priced_nusd"],
        "receipt_upper_nusd": base["accounted_upper_nusd"] + extra["accounted_upper_nusd"] + followup["accounted_upper_nusd"],
        "uncertain_or_outstanding": base["uncertain_charges"] + extra["uncertain_charges"] + followup["uncertain_charges"],
        "base_trial_requests": base["trial_reservations"],
        "phase105_extension_requests": extra["reservations"],
        "phase106_extension_requests": followup["reservations"],
        "policy_worst_nusd": base_policy + (followup_envelope if followup["claimed"] else 0),
        "remaining_existing_trial_slots": base["available_trial_slots"],
        "proposed_reservations": FOLLOWUP_COUNT, "proposed_maximum_per_request_nusd": FOLLOWUP_CEILING_NUSD,
        "proposed_policy_worst_nusd": base_policy + followup_envelope,
    }


def artifact_identity(db):
    amanda = db.get_job(PILOT_JOB)
    canonical = db.download_json(BUCKET, f"{amanda['user_id']}/{PILOT_JOB}/internal/canonical.json")
    if amanda["status"] != "complete" or canonical["totals"]["computed"] != 50:
        raise ValueError("Completed demonstration job identity changed")
    prefix = f"{amanda['user_id']}/{PILOT_JOB}"
    rendered = db.download_json(BUCKET, f"{prefix}/internal/render_validation.json")
    paths = {"source_pdf": validate_source_path(amanda), **{kind: f"{prefix}/output/memo.{kind}" for kind in ("docx", "pdf")}}
    hashes = {key: hashlib.sha256(db.download_object(BUCKET, path)).hexdigest() for key, path in paths.items()}
    if (not rendered["passed"] or any(rendered[kind]["sha256"] != hashes[kind] for kind in ("docx", "pdf"))
            or canonical["source"]["files"][0]["sha256"] != hashes["source_pdf"]):
        raise ValueError("Demonstration files differ from the completed render manifest")
    return hashes


def onboarding_inventory(db):
    settings = db._request_json("GET", "/auth/v1/settings")
    profiles = db._request_json("GET", "/rest/v1/department_profiles?select=active,role,must_change_password")
    return {
        "registration_disabled": settings.get("disable_signup"),
        "email_auth_available": settings.get("external", {}).get("email"),
        "active_profiles": sum(row["active"] is True for row in profiles),
        "first_login_pending": sum(row["active"] is True and row["must_change_password"] is True for row in profiles),
        "active_profiles_by_role": dict(Counter(row["role"] for row in profiles if row["active"] is True)),
    }


def reading_differences(labels, readings):
    counts = Counter()
    for reading in readings:
        old = labels.get(reading["observation"])
        if old is None:
            counts["unknown_label_no_content_change" if unchanged_reading(labels, reading) else
                   "unknown_observation"] += 1
            label = reading["observation"].strip()
            counts["unknown_label_syntax"] += bool(re.fullmatch(r"[Oo](?:\s*[-_:]?\s*)\d+", label))
            counts["unbound_empty_reading"] += not bool(reading["transcription"].strip() or reading["normalized_math"])
            counts["unbound_number_bearing_reading"] += bool(re.search(r"\d", reading["transcription"]))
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
        acknowledgement = result["explicit_awards"]
        rows.append({
            "question": row["question_id"], "decision": result["decision"], "marks": candidate["printed_total"],
            "proof_gaps": editor["rejection_reasons"],
            "reading_differences": reading_differences(labels, result["readings"]),
            "failed_independent_checks": sorted(key for key, passed in result["checks"].items() if not passed),
            "source_or_labels": sum(bool(re.match(r"(?i)^\s*OR\b", obs.get("transcription") or ""))
                                    for obs in candidate["observations"]),
            "explicit_source_awards": sum(point["category"] == "explicit" for point in candidate["criteria"]),
            "explicit_acknowledgements": {
                "count": len(acknowledgement),
                "none_placeholders": sum(label.strip().lower().rstrip(".") in _NO_CHANGE for label in acknowledgement),
                "explicit_id_shape": sum(bool(re.fullmatch(r"[Ee]\d+", label.strip())) for label in acknowledgement),
                "observation_id_shape": sum(label.strip() in labels for label in acknowledgement),
            },
            "proposed_branch_totals": editor["scheme"]["branch_totals"],
            "duplicate_observation_links": sum(len(item["duplicate_links"]) for item in editor["scheme"]["criteria"]),
        })
    return rows


def followup_usage(db):
    return extension_usage(db, prefix=FOLLOWUP_LEDGER, first_slot=FOLLOWUP_START,
                           slot_count=FOLLOWUP_COUNT, slot_ceiling=FOLLOWUP_CEILING_NUSD)


def require_followup_capacity(db):
    finance = financial_inventory(db)
    if (finance["uncertain_or_outstanding"] or finance["remaining_existing_trial_slots"]
            or finance["base_trial_requests"] != 100
            or finance["phase105_extension_requests"] != EXTENSION_COUNT
            or finance["proposed_policy_worst_nusd"] > min(FOLLOWUP_WORST_NUSD, CUMULATIVE_CEILING_NUSD)
            or followup_usage(db)["claimed"]):
        raise ValueError("The append-only Phase 10.6 credit capacity does not match its authorisation")
    return finance


class FollowupLedger(CreditLedger):
    def __init__(self, db, trial, job_id, run_id):
        super().__init__(db)
        self.bound_trial_job_id = job_id
        self.before = require_followup_capacity(db)
        self.next_slot = FOLLOWUP_START
        self.lock = Lock()
        self.db.upload_json(BUCKET, f"{FOLLOWUP_LEDGER}/claim.json", {
            "run_id": run_id, "job_id": job_id, "source_sha256": trial.source_sha256,
            "maximum_requests": FOLLOWUP_COUNT, "maximum_request_nusd": FOLLOWUP_CEILING_NUSD,
        }, upsert=False)

    def reserve(self, stage: str, request_ceiling_nusd: int) -> Reservation:
        if stage != "guideline_verify" or not 0 < request_ceiling_nusd <= FOLLOWUP_CEILING_NUSD:
            raise ProviderError("OPENAI_REQUEST_BUDGET_EXCEEDED", "The follow-up request exceeds the approved ceiling.")
        with self.lock:
            slot = self.next_slot
            if slot >= FOLLOWUP_START + FOLLOWUP_COUNT:
                raise ProviderError("OPENAI_CREDIT_BUDGET_EXHAUSTED", "The seven follow-up requests are booked.")
            self.db.upload_json(BUCKET, f"{FOLLOWUP_LEDGER}/{slot:03d}-reservation.json", {
                "stage": stage, "model": MODEL, "trial_job_id": self.bound_trial_job_id,
                "request_ceiling_nusd": request_ceiling_nusd,
                "slot_ceiling_nusd": FOLLOWUP_CEILING_NUSD,
            }, upsert=False)
            self.next_slot += 1
            return Reservation(slot, request_ceiling_nusd)

    def finish(self, reservation: Reservation, receipt: dict) -> None:
        self.db.upload_json(BUCKET, f"{FOLLOWUP_LEDGER}/{reservation.slot:03d}-receipt.json", receipt, upsert=False)


def _followup_candidate(candidate, outcome, labels):
    revised = copy.deepcopy(candidate)
    observed_by_id = {row["evidence_id"]: row for row in revised["observations"]}
    reading_counts = Counter(row["observation"] for row in outcome["readings"])
    for reading in outcome["readings"]:
        source = labels.get(reading["observation"])
        if (source is None or source.get("kind") == "diagram_entry"
                or source["evidence_id"] not in candidate["solution_ids"]
                or reading_counts[reading["observation"]] != 1 or not reading["transcription"].strip()):
            continue
        observed_by_id[source["evidence_id"]].update(
            {field: reading[field] for field in ("transcription", "normalized_math")}
        )
    return revised


def followup_tasks(quality, prior):
    """Turn the first responses into one independent, whole-item check per unresolved proposal."""
    targets = {}
    for key, outcome in quality.results.items():
        if outcome["decision"] not in {"repair_required", "insufficient"} or prior["items"][key]["accepted"]:
            continue
        candidate, original_prompt, labels, _, ref, _ = quality.tasks[key]
        context = json.loads(original_prompt.rsplit("\nSource packet\n", 1)[1])["assessment"]
        revised = _followup_candidate(candidate, outcome, labels)
        context["previous_review"] = {
            "evidence_gap": outcome["reason"][:360],
            "open_checks": [key for key, passed in outcome["checks"].items() if not passed],
            "previous_provisional_awards": [
                [criterion["count"], criterion["code"], criterion["descriptor"][:80]] for criterion in outcome["criteria"]
            ],
            "instruction": "Independently verify the revised reading before accepting it. A prior suggestion is not proof. Resolve source annotation, complete branch and evidence association in this single response.",
        }
        prompt, labels, explicit = question_packet(revised, context)
        ceiling = complete_guideline_ceiling(prompt, quality.schema, quality.crops[ref])
        targets[key] = (revised, prompt, labels, explicit, ref, ceiling)
    if len(targets) != FOLLOWUP_COUNT:
        raise ValueError("The approved follow-up scope no longer contains exactly seven items")
    return targets


def prepare_followup(quality, prior):
    targets = followup_tasks(quality, prior)
    finance = require_followup_capacity(quality.db)
    caps = [task[-1] for task in targets.values()]
    plan = {
        **finance, "planned_items": {task[0]["question_id"]: task[-1] for task in targets.values()},
        "largest_request_ceiling_nusd": max(caps), "fits_individual_limits": max(caps) <= FOLLOWUP_CEILING_NUSD,
        "trial_active": quality.trial.not_before <= datetime.now(UTC) <= quality.trial.expires_at,
    }
    return targets, plan


def run_followup(quality, targets, run_id, private_prefix, progress):
    if os.environ.get("GITHUB_RUN_ATTEMPT") != "1" or any(task[-1] > FOLLOWUP_CEILING_NUSD for task in targets.values()):
        raise ValueError("The Phase 10.6 work must start once and fit every reservation")
    quality.trial.require_active(datetime.now(UTC))
    ledger = FollowupLedger(quality.db, quality.trial, quality.job["id"], run_id)
    quality.infer(targets, private_prefix, progress, ledger)
    settled = followup_usage(quality.db)
    return {
        "requests": settled["reservations"], "successful_responses": settled["provider_successes"],
        "input_tokens": settled["input_tokens"], "output_tokens": settled["output_tokens"],
        "new_priced_nusd": settled["priced_nusd"], "uncertain_charges": settled["uncertain_charges"],
        "cumulative_priced_nusd": ledger.before["cumulative_priced_nusd"] + settled["priced_nusd"],
        "worst_cumulative_nusd": ledger.before["proposed_policy_worst_nusd"],
        "provider_errors": dict(Counter(quality.provider_errors.values())),
    }


def reuse_followup(quality, prior, run_id):
    if not re.fullmatch(r"\d{1,20}", run_id):
        raise ValueError("An exact Phase 10.6 response run is required")
    claim = quality.db.download_json(BUCKET, f"{FOLLOWUP_LEDGER}/claim.json")
    if (claim["run_id"] != run_id or claim["job_id"] != quality.job["id"]
            or claim["source_sha256"] != quality.trial.source_sha256):
        raise ValueError("Saved follow-up claim does not match the bound job")
    prefix = f"{quality.trial.owner_id}/phase106-comparisons/{run_id}"
    saved = quality.db.download_json(BUCKET, f"{prefix}/verification.json")
    if set(saved["items"]) != set(prior["items"]) or followup_usage(quality.db)["provider_successes"] != FOLLOWUP_COUNT:
        raise ValueError("The saved Phase 10.6 response set is incomplete")
    validator = Draft202012Validator(quality.schema)
    for key, task in followup_tasks(quality, prior).items():
        row = quality.db.download_json(BUCKET, f"{prefix}/editor/{key}.json")
        if (row["draft_digest"] != key or row["candidate"] != task[0]
                or row["source_crop_digest"] != quality.assets[task[4]]["sha256"]
                or not validator.is_valid(row["response"])
                or row["response"] != saved["items"][key]["editor"]["outcome"]):
            raise ValueError("A saved follow-up response does not match the independently checked draft")
        quality.results[key] = row["response"]
        quality.tasks[key] = task
    return saved
