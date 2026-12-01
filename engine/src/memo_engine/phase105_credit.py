"""Append-only credit allowance for the single isolated Phase 10.5 recovery."""

from __future__ import annotations

import re
from threading import Lock

from .ai_router import ProviderError
from .openai_credit import (
    BUCKET, CUMULATIVE_CEILING_NUSD, LEDGER, MODEL, CreditLedger, Reservation, reconcile_ledger,
)


EXTENSION = LEDGER + "-extensions/phase105"
EXTENSION_COUNT = 24
REQUEST_CEILING_NUSD = 10_000_000
EXISTING_SLOTS = 2
MAX_REQUESTS = EXISTING_SLOTS + EXTENSION_COUNT
EXTENSION_START = 200
APPROVED_UPPER_NUSD = 1_946_409_600


def extension_usage(db, *, prefix=EXTENSION, first_slot=EXTENSION_START,
                    slot_count=EXTENSION_COUNT, slot_ceiling=REQUEST_CEILING_NUSD) -> dict:
    entries = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}", body={
        "prefix": prefix, "limit": 2 * slot_count + 2, "offset": 0,
    })
    names = {entry["name"] for entry in entries}
    if len(names) != len(entries):
        raise ValueError("Duplicate recovery ledger entries")
    bookings = {}
    receipts = set()
    for name in names - {"claim.json"}:
        if not re.fullmatch(r"\d{3}-(reservation|receipt)\.json", name):
            raise ValueError("Unrecognised recovery ledger entry")
        slot = int(name[:3])
        if not first_slot <= slot < first_slot + slot_count:
            raise ValueError("Unrecognised recovery ledger slot")
        if name.endswith("-reservation.json"):
            bookings[slot] = db.download_json(BUCKET, f"{prefix}/{name}")
        else:
            receipts.add(slot)
    if ((bookings or receipts) and "claim.json" not in names) or not receipts <= bookings.keys():
        raise ValueError("Recovery ledger is missing its authorisation or reservation")
    counters = {"claimed": "claim.json" in names, "reservations": len(bookings), "provider_successes": 0,
                "input_tokens": 0, "output_tokens": 0, "priced_nusd": 0, "uncertain_charges": 0,
                "accounted_upper_nusd": 0}
    for slot, booking in bookings.items():
        ceiling = booking["request_ceiling_nusd"]
        if (type(ceiling) is not int or not 0 < ceiling <= slot_ceiling
                or booking["model"] != MODEL or booking["stage"] != "guideline_verify"):
            raise ValueError("Invalid recovery reservation")
        receipt = db.download_json(BUCKET, f"{prefix}/{slot:03d}-receipt.json") if slot in receipts else {}
        usage = receipt.get("usage") or {}
        priced = usage.get("estimated_cost_nusd")
        accounted = receipt.get("charged_budget_nusd", ceiling)
        if type(accounted) is not int or not 0 <= accounted <= ceiling:
            raise ValueError("Invalid recovery receipt")
        if priced is not None and (type(priced) is not int or not 0 <= priced <= accounted):
            raise ValueError("Unreconciled recovery credit usage")
        counters["provider_successes"] += receipt.get("status") == "success"
        counters["input_tokens"] += usage.get("input_tokens") or 0
        counters["output_tokens"] += usage.get("output_tokens") or 0
        counters["priced_nusd"] += priced or 0
        counters["uncertain_charges"] += priced is None
        counters["accounted_upper_nusd"] += accounted
    return counters


def recovery_capacity(db) -> tuple[dict, dict, int]:
    base = reconcile_ledger(db)
    extra = extension_usage(db)
    worst = base["supervised_worst_case_nusd"] + EXTENSION_COUNT * REQUEST_CEILING_NUSD
    if (worst > min(APPROVED_UPPER_NUSD, CUMULATIVE_CEILING_NUSD) or base["uncertain_charges"]
            or base["available_trial_slots"] != EXISTING_SLOTS or extra["claimed"]):
        raise ValueError("The reconciled ledger does not match the approved recovery capacity")
    return base, extra, worst


class RecoveryLedger(CreditLedger):
    def __init__(self, db, job_id: str, source_digest: str, run_id: str):
        super().__init__(db, bound_trial_job_id=job_id)
        self.before, _, self.worst = recovery_capacity(db)
        db.upload_json(BUCKET, f"{EXTENSION}/claim.json", {
            "run_id": run_id, "job_id": job_id, "source_sha256": source_digest,
            "maximum_requests": MAX_REQUESTS, "extension_slot_ceiling_nusd": REQUEST_CEILING_NUSD,
        }, upsert=False)
        self.lock = Lock()
        self.booked = 0

    def reserve(self, stage: str, request_ceiling_nusd: int) -> Reservation:
        if stage != "guideline_verify" or not 0 < request_ceiling_nusd <= REQUEST_CEILING_NUSD:
            raise ProviderError("OPENAI_REQUEST_BUDGET_EXCEEDED", "The scoped recovery request exceeds its allowance.")
        with self.lock:
            if self.booked >= MAX_REQUESTS:
                raise ProviderError("OPENAI_CREDIT_BUDGET_EXHAUSTED", "The recovery allowance is exhausted.")
            if self.booked < EXISTING_SLOTS:
                reservation = super().reserve(stage, request_ceiling_nusd)
            else:
                slot = EXTENSION_START + self.booked - EXISTING_SLOTS
                try:
                    self.db.upload_json(BUCKET, f"{EXTENSION}/{slot:03d}-reservation.json", {
                        "stage": stage, "model": MODEL, "trial_job_id": self.bound_trial_job_id,
                        "request_ceiling_nusd": request_ceiling_nusd, "slot_ceiling_nusd": REQUEST_CEILING_NUSD,
                    }, upsert=False)
                except Exception:
                    raise ProviderError("OPENAI_LEDGER_UNAVAILABLE", "The recovery credit reservation could not be stored.") from None
                reservation = Reservation(slot, request_ceiling_nusd)
            self.booked += 1
            return reservation

    def finish(self, reservation: Reservation, receipt: dict) -> None:
        if reservation.slot < EXTENSION_START:
            return super().finish(reservation, receipt)
        try:
            self.db.upload_json(BUCKET, f"{EXTENSION}/{reservation.slot:03d}-receipt.json", receipt, upsert=False)
        except Exception:
            raise ProviderError("OPENAI_LEDGER_UNAVAILABLE", "The recovery credit receipt could not be stored.") from None
