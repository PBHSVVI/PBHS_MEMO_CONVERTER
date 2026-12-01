"""Authorise one owner upload for the supervised Luna-only trial."""

from __future__ import annotations

import json
import os
import re
import urllib.error
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

from .ai_router import ProviderError
from .http import SupabaseRest
from .openai_credit import BUCKET, LEDGER, PBHS_URL, PILOT_JOB, storage_conflict

AUTHORIZATION_ENV = "MEMO_LUNA_TRIAL_AUTHORIZATION"
STAFF_TOKEN_ENV = "MEMO_LUNA_STAFF_WORKER_TOKEN"
BINDING_PATH = LEDGER + "-authorizations/phase101a.json"


class LunaTrialFailure(RuntimeError):
    """A trial infrastructure failure, separate from teacher review."""

    def __init__(self, code: str, message: str, stage: str = "authorization") -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message
        self.stage = stage


@dataclass(frozen=True)
class StaffLunaSource:
    owner_id: str
    source_name: str
    source_sha256: str


def _utc_time(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("UTC offset missing")
    return instant.astimezone(UTC)


@dataclass(frozen=True)
class LunaTrial:
    owner_id: str
    source_name: str
    source_sha256: str
    not_before: datetime
    expires_at: datetime

    @classmethod
    def parse(cls, payload: str) -> LunaTrial:
        try:
            raw = json.loads(payload)
            owner = str(UUID(raw["owner_id"]))
            name, digest = raw["source_name"], raw["source_sha256"]
            start, end = _utc_time(raw["not_before"]), _utc_time(raw["expires_at"])
            if (not isinstance(name, str) or not 5 <= len(name) <= 180
                    or re.search(r"[/\\\x00-\x1f]", name) or not name.lower().endswith(".pdf")
                    or not re.fullmatch(r"[a-f0-9]{64}", digest)
                    or not timedelta(0) < end - start <= timedelta(days=7)):
                raise ValueError("Invalid trial scope")
        except (KeyError, TypeError, ValueError, AttributeError):
            raise LunaTrialFailure("LUNA_TRIAL_CONFIG_INVALID", "The trial authorisation is invalid.") from None
        return cls(owner, name, digest, start, end)

    def require_active(self, now: datetime) -> None:
        if not self.not_before <= now <= self.expires_at:
            raise LunaTrialFailure("LUNA_TRIAL_WINDOW_CLOSED", "The trial authorisation window is closed.")

    @staticmethod
    def matches_filing(job: dict[str, Any]) -> bool:
        filing = job.get("filing_metadata") or {}
        return (
            job.get("filing_contract_version") == "1.0"
            and type(filing) is dict
            and filing.get("subject_scope") == "mathematics"
            and filing.get("assessment_type") == "examination"
            and filing.get("form") == 3
            and filing.get("year") == 2026
            and filing.get("term") == 4
            and filing.get("paper") == {"applicability": "required", "value": 1}
        )

    def candidate(self, job: dict[str, Any]) -> bool:
        if job.get("id") == PILOT_JOB or job.get("user_id") != self.owner_id:
            return False
        if not (job.get("source_filename") == self.source_name or self.matches_filing(job)):
            return False
        return _utc_time(job["created_at"]) >= self.not_before

    def require_source(self, db: SupabaseRest, job: dict[str, Any], digest: str, *, now: datetime) -> None:
        self.require_active(now)
        if (db.base != PBHS_URL or not self.candidate(job) or not self.matches_filing(job)
                or job.get("source_filename") != self.source_name or digest != self.source_sha256):
            raise LunaTrialFailure("LUNA_TRIAL_SOURCE_MISMATCH",
                                   "The owner, filing details or uploaded PDF do not match the authorised trial.")

    def bind(self, db: SupabaseRest, job: dict[str, Any], digest: str, *, now: datetime) -> None:
        self.require_source(db, job, digest, now=now)
        binding = {"job_id": job["id"], "owner_id": self.owner_id, "source_sha256": digest}
        try:
            db.upload_json(BUCKET, BINDING_PATH, binding, upsert=False)
        except Exception as conflict:
            if storage_conflict(conflict):
                try:
                    existing = db.download_json(BUCKET, BINDING_PATH)
                except Exception:
                    raise LunaTrialFailure("LUNA_TRIAL_BINDING_UNAVAILABLE",
                                           "The private trial binding could not be verified.") from None
                if existing == binding:
                    return
                raise LunaTrialFailure("LUNA_TRIAL_ALREADY_BOUND",
                                       "A different job already holds the single trial authorisation.") from None
            raise LunaTrialFailure("LUNA_TRIAL_BINDING_UNAVAILABLE",
                                   "The private trial binding could not be recorded.") from None


def archive_previous_visual_attempt(db: SupabaseRest, job: dict[str, Any]) -> None:
    attempt = int(job.get("attempt_count") or 0)
    if attempt < 2:
        return
    prefix = f"{job['user_id']}/{job['id']}/internal"
    archive = f"{prefix}/revisions/luna-before-attempt-{attempt}"
    try:
        for name in ("ingestion.json", "normalized.json", "visual/evidence.json", "visual/evidence.checkpoint.json"):
            try:
                original = db.download_object(BUCKET, f"{prefix}/{name}")
            except Exception as error:
                cause = error.__cause__
                if isinstance(cause, urllib.error.HTTPError) and (
                    cause.code == 404 or (cause.code == 400 and "not found" in str(error).lower())
                ):
                    continue  # An earlier failure may have preceded this artifact.
                raise
            destination = f"{archive}/{name}"
            try:
                db.upload_object(BUCKET, destination, original, content_type="application/json", upsert=False)
            except Exception as error:
                if not storage_conflict(error) or db.download_object(BUCKET, destination) != original:
                    raise
    except Exception:
        raise LunaTrialFailure("LUNA_TRIAL_ARCHIVE_UNAVAILABLE",
                               "The previous visual attempt could not be preserved.") from None


def select_trial(job: dict[str, Any], payload: str) -> bool:
    return bool(payload and LunaTrial.parse(payload).candidate(job))


def strict_stage(callback: Callable, stage: str) -> Callable:
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return callback(*args, **kwargs)
        except ProviderError as error:
            raise LunaTrialFailure(error.code, error.public_message, stage) from None
    return call


def main() -> int:
    """Select the route before the Actions runner receives a Luna credential."""
    payload = os.environ.get(AUTHORIZATION_ENV, "")
    staff_configured = (os.environ.get("MEMO_OPERATION", "process") == "process"
                        and os.environ.get("MEMO_LUNA_STAFF_CONFIGURED") == "true")
    db = None
    try:
        trial = False
        staff = False
        process = os.environ.get("MEMO_OPERATION", "process") == "process"
        if staff_configured:
            from .rolling_credit import StaffCreditRPC
            db = SupabaseRest()
            staff = StaffCreditRPC(
                db, os.environ[STAFF_TOKEN_ENV], os.environ["MEMO_JOB_ID"],
            ).scope()
        if process and payload and not staff:
            db = SupabaseRest()
            if db.base != PBHS_URL:
                raise LunaTrialFailure("LUNA_TRIAL_PROJECT_INVALID", "The worker project is outside the approved route.")
            trial = select_trial(db.get_job(os.environ["MEMO_JOB_ID"]), payload)
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            output.write(f"luna_trial={str(trial).lower()}\n")
            if os.environ.get("MEMO_LUNA_STAFF_CONFIGURED") == "true":
                output.write(f"luna_staff={str(staff).lower()}\n")
        print("Staff Luna route selected." if staff else "Supervised Luna route selected." if trial else "Existing job route selected.")
    except LunaTrialFailure as error:
        print(error.code)
        return 1
    except Exception:
        if staff_configured and db is not None and db.base == PBHS_URL:
            try:
                db.patch_job(os.environ["MEMO_JOB_ID"], "dispatched", {
                    "status": "failed_retryable", "stage": "luna_provider_failed",
                    "error_code": "STAFF_LUNA_ROUTE_UNAVAILABLE",
                    "error_message": "Staff conversion authorisation is temporarily unavailable.",
                    "updated_at": datetime.now(UTC).isoformat(),
                })
            except Exception:
                pass
        print("LUNA_TRIAL_ROUTE_UNAVAILABLE")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
