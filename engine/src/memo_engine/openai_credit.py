from __future__ import annotations

import os
import re
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .ai_router import ProviderError
from .http import SupabaseRest

MODEL = "gpt-6-luna"
PILOT_JOB = "9544a589-ef6f-4f52-946b-a29ac0cdab43"
PBHS_URL = "https://njrqiurqljwtuqrvguhj.supabase.co"
BUCKET = "memo-files"
LEDGER = "phase85-included-credit/2026-11-26"
SLOT_CEILING_NUSD = 20_000_000
SLOT_COUNT = 100
CUMULATIVE_CEILING_NUSD = SLOT_COUNT * SLOT_CEILING_NUSD
TRIAL_SLOT_COUNT = 100
TRIAL_SLOT_CEILING_NUSD = 15_000_000


def _enabled(env: Any, name: str) -> bool:
    return env.get(name, "").strip().lower() == "true"


def credit_eligible(env: Any) -> bool:
    return bool(
        _enabled(env, "MEMO_OPENAI_INCLUDED_CREDIT_CONFIRMED")
        and re.fullmatch(r"org[-_][a-zA-Z0-9_-]+", env.get("MEMO_OPENAI_ORGANIZATION", ""))
        and re.fullmatch(r"proj_[a-zA-Z0-9_-]+", env.get("MEMO_OPENAI_PROJECT", ""))
        and env.get("OPENAI_API_KEY", "").strip()
    )


def private_job_enabled(env: Any, job_id: str | None) -> bool:
    return (
        bool(job_id and (job_id == PILOT_JOB or job_id == env.get("MEMO_LUNA_BOUND_JOB")))
        and _enabled(env, "MEMO_OPENAI_SCHOOL_PRIVATE_APPROVED")
        and env.get("MEMO_PRIVACY_MODE", "APPROVED_EXTERNAL_ONLY").upper() == "APPROVED_EXTERNAL_ONLY"
        and env.get("SUPABASE_URL", "").rstrip("/") == PBHS_URL
    )


@dataclass(frozen=True)
class Reservation:
    slot: int
    request_ceiling_nusd: int


def storage_conflict(exc: Exception) -> bool:
    error = exc.__cause__
    return isinstance(error, urllib.error.HTTPError) and (
        error.code == 409 or (error.code == 400 and "already exists" in str(exc).lower())
    )


class CreditLedger:
    """Immutable per-request reservations shared by qualification and worker runs.

    Each storage slot is claimed with x-upsert=false. Only the winning writer may
    make its one POST. A crashed or uncertain request still consumes its slot.
    Legacy and supervised-trial slots are disjoint. The trial range is usable
    only after all legacy headroom and the full trial range fit under $2.
    """

    def __init__(self, db: SupabaseRest, *, synthetic: bool = False,
                 bound_trial_job_id: str | None = None) -> None:
        if db.base != PBHS_URL:
            raise ProviderError("OPENAI_LEDGER_TARGET_INVALID", "The credit ledger project is not approved.")
        self.db = db
        self.synthetic = synthetic
        self.bound_trial_job_id = bound_trial_job_id
        if bound_trial_job_id:
            if synthetic:
                raise ValueError("A trial reservation cannot use a synthetic slot")
            require_trial_capacity(db)
        self.next_slot = SLOT_COUNT if bound_trial_job_id else 2

    def reserve(self, stage: str, request_ceiling_nusd: int) -> Reservation:
        slot_ceiling = TRIAL_SLOT_CEILING_NUSD if self.bound_trial_job_id else SLOT_CEILING_NUSD
        if not 0 < request_ceiling_nusd <= slot_ceiling:
            raise ProviderError("OPENAI_REQUEST_BUDGET_EXCEEDED", "The request exceeds its credit reservation.")
        if self.synthetic:
            slots = (0,) if stage == "visual" else (1,)
        else:
            limit = SLOT_COUNT + TRIAL_SLOT_COUNT if self.bound_trial_job_id else SLOT_COUNT
            slots = range(self.next_slot, limit)
        for slot in slots:
            path = f"{LEDGER}/{slot:03d}-reservation.json"
            try:
                self.db.upload_json(BUCKET, path, {
                    "stage": stage,
                    "synthetic": self.synthetic,
                    "model": MODEL,
                    "request_ceiling_nusd": request_ceiling_nusd,
                    "slot_ceiling_nusd": slot_ceiling,
                    **({"trial_job_id": self.bound_trial_job_id} if self.bound_trial_job_id else {}),
                }, upsert=False)
            except Exception as exc:
                if storage_conflict(exc):
                    continue
                raise ProviderError("OPENAI_LEDGER_UNAVAILABLE", "The credit reservation could not be verified.") from None
            if not self.synthetic:
                self.next_slot = slot + 1
            return Reservation(slot, request_ceiling_nusd)
        raise ProviderError("OPENAI_CREDIT_BUDGET_EXHAUSTED", "The included-credit request allowance is exhausted.")

    def finish(self, reservation: Reservation, receipt: dict[str, Any]) -> None:
        try:
            self.db.upload_json(BUCKET, f"{LEDGER}/{reservation.slot:03d}-receipt.json", receipt, upsert=False)
        except Exception:
            raise ProviderError("OPENAI_LEDGER_UNAVAILABLE", "The credit receipt could not be stored.") from None


def reconcile_ledger(db: SupabaseRest) -> dict[str, Any]:
    """Read reservations and receipts without exporting any provider payloads."""
    CreditLedger(db)
    total_slots = SLOT_COUNT + TRIAL_SLOT_COUNT
    entries = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}", body={
        "prefix": LEDGER, "limit": total_slots * 2 + 1, "offset": 0,
    })
    if not isinstance(entries, list):
        raise ValueError("Invalid credit inventory")
    names = {row.get("name") for row in entries}
    if len(names) != len(entries) or any(
        not isinstance(name, str) or not re.fullmatch(r"\d{3}-(reservation|receipt)\.json", name)
        or int(name[:3]) >= total_slots for name in names
    ):
        raise ValueError("Unexpected credit inventory")
    ordered = sorted(names)
    with ThreadPoolExecutor(max_workers=8) as workers:
        records = dict(zip(ordered, workers.map(lambda name: db.download_json(BUCKET, f"{LEDGER}/{name}"), ordered)))
    stages = {}
    count = uncertain = total_priced = total_upper = 0
    legacy_count = legacy_worker_count = legacy_upper = trial_count = trial_priced = 0
    trial_successes = trial_input_tokens = trial_output_tokens = 0
    for name, reservation in records.items():
        if not name.endswith("-reservation.json"):
            if name.replace("-receipt", "-reservation") not in records:
                raise ValueError("Credit receipt lacks a reservation")
            continue
        slot = int(name[:3])
        trial_slot = slot >= SLOT_COUNT
        slot_ceiling = TRIAL_SLOT_CEILING_NUSD if trial_slot else SLOT_CEILING_NUSD
        ceiling = reservation.get("request_ceiling_nusd")
        if type(ceiling) is not int or not 0 < ceiling <= slot_ceiling:
            raise ValueError("Invalid credit reservation")
        count += 1
        receipt = records.get(name.replace("-reservation", "-receipt")) or {}
        usage = receipt.get("usage") or {}
        priced = usage.get("estimated_cost_nusd")
        upper = receipt.get("charged_budget_nusd", ceiling)
        if type(upper) is not int or not 0 <= upper <= ceiling:
            raise ValueError("Invalid credit receipt")
        if priced is not None and (type(priced) is not int or not 0 <= priced <= upper):
            raise ValueError("Invalid priced usage")
        stage = reservation.get("stage")
        if stage not in {"visual", "semantic", "marking", "guideline_verify", "guideline_repair"}:
            raise ValueError("Unexpected credit stage")
        counters = stages.setdefault(stage, {"calls": 0, "priced_nusd": 0, "upper_nusd": 0})
        counters["calls"] += 1
        counters["priced_nusd"] += priced or 0
        counters["upper_nusd"] += upper
        uncertain += priced is None
        total_priced += priced or 0
        total_upper += upper
        if trial_slot:
            trial_count += 1
            trial_priced += priced or 0
            trial_successes += receipt.get("status") == "success"
            trial_input_tokens += usage.get("input_tokens") or 0
            trial_output_tokens += usage.get("output_tokens") or 0
        else:
            legacy_count += 1
            legacy_worker_count += slot >= 2
            legacy_upper += upper
    return {"reservations": count, "uncertain_charges": uncertain, "priced_nusd": total_priced,
            "accounted_upper_nusd": total_upper,
            "available_worker_slots": SLOT_COUNT - 2 - legacy_worker_count,
            "trial_reservations": trial_count, "trial_priced_nusd": trial_priced,
            "trial_provider_successes": trial_successes,
            "trial_input_tokens": trial_input_tokens, "trial_output_tokens": trial_output_tokens,
            "available_trial_slots": TRIAL_SLOT_COUNT - trial_count,
            "supervised_worst_case_nusd": legacy_upper + (SLOT_COUNT - legacy_count) * SLOT_CEILING_NUSD
            + TRIAL_SLOT_COUNT * TRIAL_SLOT_CEILING_NUSD,
            "by_stage": stages}


def require_trial_capacity(db: SupabaseRest, *, unstarted: bool = False) -> dict[str, Any]:
    try:
        report = reconcile_ledger(db)
    except Exception:
        raise ProviderError("OPENAI_LEDGER_UNAVAILABLE", "The included-credit ledger could not be reconciled.") from None
    if (report["supervised_worst_case_nusd"] > CUMULATIVE_CEILING_NUSD
            or not report["available_trial_slots"]
            or (unstarted and report["trial_reservations"])):
        raise ProviderError("OPENAI_CREDIT_BUDGET_EXHAUSTED",
                            "The supervised trial cannot fit within the included-credit ceiling.")
    return report


if __name__ == "__main__":
    import json
    try:
        print("OpenAI ledger " + json.dumps(reconcile_ledger(SupabaseRest()), sort_keys=True))
    except Exception:
        raise SystemExit("The private credit ledger could not be reconciled.") from None
