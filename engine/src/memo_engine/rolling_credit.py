"""Phase 10.7 reconciliation and private transactional worker client."""

from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor

from .ai_router import ProviderError
from .openai_adapter import CACHE_WRITE_RATE, CACHED_RATE, INPUT_RATE, OUTPUT_RATE, _usage
from .openai_credit import BUCKET, LEDGER, MODEL, PBHS_URL, SLOT_CEILING_NUSD, SLOT_COUNT, TRIAL_SLOT_CEILING_NUSD, TRIAL_SLOT_COUNT
from .phase105_credit import EXTENSION, EXTENSION_COUNT, EXTENSION_START, REQUEST_CEILING_NUSD
from .phase106_recovery import FOLLOWUP_CEILING_NUSD, FOLLOWUP_COUNT, FOLLOWUP_LEDGER, FOLLOWUP_START


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _inventory(db, prefix, policies, *, claim=False):
    limit = len(policies) * 2 + int(claim) + 1
    entries = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}", body={"prefix": prefix, "limit": limit, "offset": 0})
    names = [row.get("name") for row in entries]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate credit inventory entry")
    for name in names:
        if name == "claim.json" and claim:
            continue
        if not isinstance(name, str) or not re.fullmatch(r"\d{3}-(reservation|receipt)\.json", name) or int(name[:3]) not in policies:
            raise ValueError("Unexpected credit inventory")
    with ThreadPoolExecutor(max_workers=8) as pool:
        data = dict(zip(names, pool.map(lambda name: db.download_json(BUCKET, f"{prefix}/{name}"), names)))
    if claim and data and "claim.json" not in data:
        raise ValueError("Missing extension authorisation")
    return data


def _verified_legacy_use(receipt, reserved):
    usage = receipt.get("usage") or {}
    model = receipt.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"gpt-6-luna(?:-\d{4}-\d{2}-\d{2})?", model):
        return None
    recalculated = _usage({"usage": {
        "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
        "input_tokens_details": {"cached_tokens": usage.get("cached_input_tokens"),
                                 "cache_write_tokens": usage.get("cache_write_tokens")},
    }})
    upper, priced = receipt.get("charged_budget_nusd"), usage.get("estimated_cost_nusd")
    if (not recalculated or type(upper) is not int or type(priced) is not int
            or not 0 <= priced <= upper <= reserved or upper != recalculated["estimated_upper_cost_nusd"]
            or priced != recalculated["estimated_cost_nusd"]):
        return None
    return priced, upper


def _account_objects(records, policies):
    totals = dict(priced_nusd=0, settled_upper_nusd=0, outstanding_nusd=0, uncertain_nusd=0,
                  unbooked_headroom_nusd=0, reservations=0, missing_receipts=0, uncertain_receipts=0)
    for slot, maximum in policies.items():
        reservation = records.get(f"{slot:03d}-reservation.json")
        receipt = records.get(f"{slot:03d}-receipt.json")
        if reservation is None:
            if receipt is not None:
                raise ValueError("Receipt without credit reservation")
            totals["unbooked_headroom_nusd"] += maximum
            continue
        ceiling = reservation.get("request_ceiling_nusd")
        stage = reservation.get("stage")
        if (type(ceiling) is not int or not 0 < ceiling <= maximum or reservation.get("model") != MODEL
                or stage not in {"visual", "semantic", "marking", "guideline_verify", "guideline_repair"}):
            raise ValueError("Malformed historical reservation")
        totals["reservations"] += 1
        if receipt is None:
            totals["outstanding_nusd"] += ceiling
            totals["missing_receipts"] += 1
            continue
        if receipt.get("stage") != stage or (receipt.get("usage") and not isinstance(receipt["usage"], dict)):
            raise ValueError("Historical receipt scope does not match its reservation")
        verified = _verified_legacy_use(receipt, ceiling)
        if verified is None:
            totals["uncertain_nusd"] += ceiling
            totals["uncertain_receipts"] += 1
        else:
            priced, upper = verified
            totals["priced_nusd"] += priced
            totals["settled_upper_nusd"] += upper
    return totals


def historical_inventory(db) -> dict:
    """Hold all capacity still reachable by an older writer, without double counting it."""
    if db.base != PBHS_URL:
        raise ValueError("Credit project is outside scope")
    ext_root = LEDGER + "-extensions"
    folders = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}", body={"prefix": ext_root, "limit": 50, "offset": 0})
    if {row.get("name") for row in folders} != {"phase105", "phase106"} or len(folders) != 2:
        raise ValueError("Unknown legacy credit extension")
    original = {i: SLOT_CEILING_NUSD if i < SLOT_COUNT else TRIAL_SLOT_CEILING_NUSD
                for i in range(SLOT_COUNT + TRIAL_SLOT_COUNT)}
    namespaces = {
        LEDGER: original,
        EXTENSION: dict.fromkeys(range(EXTENSION_START, EXTENSION_START + EXTENSION_COUNT), REQUEST_CEILING_NUSD),
        FOLLOWUP_LEDGER: dict.fromkeys(range(FOLLOWUP_START, FOLLOWUP_START + FOLLOWUP_COUNT), FOLLOWUP_CEILING_NUSD),
    }
    data = {prefix: _inventory(db, prefix, policies, claim=prefix != LEDGER) for prefix, policies in namespaces.items()}
    parts = {prefix: _account_objects(data[prefix], policies) for prefix, policies in namespaces.items()}
    totals = {key: sum(part[key] for part in parts.values()) for key in parts[LEDGER]}
    return {
        **totals, "history_digest": digest(data), "by_namespace": parts,
        "remaining_pilot_after_legacy_headroom_nusd": 2_000_000_000 - sum(totals[key] for key in (
            "settled_upper_nusd", "outstanding_nusd", "uncertain_nusd", "unbooked_headroom_nusd")),
    }


class Phase107CreditRPC:
    """The three Phase 10.7 operations on the existing server-side HTTPS API."""

    prefix = "pbhs_phase107_"
    worker_header = "X-PBHS-Phase107-Worker"

    def __init__(self, db, worker_token):
        if db.base != PBHS_URL or not re.fullmatch(r"[0-9a-f]{64}", worker_token):
            raise ValueError("The isolated PBHS HTTPS worker is not configured")
        self.db = db
        self.worker_token = worker_token

    def _call(self, operation, body):
        raw = self.db._request_bytes(
            "POST", f"/rest/v1/rpc/{self.prefix}{operation}",
            body=json.dumps(body).encode("utf-8"), content_type="application/json",
            extra_headers={self.worker_header: self.worker_token},
        )
        return json.loads(raw)

    def balance(self):
        result = self._call("balance", {})
        if not isinstance(result, dict):
            raise ValueError("The transactional balance is unavailable")
        return result

    def claim(self, body):
        return self._call("claim", body)

    def settle(self, body):
        return self._call("settle", body)


class StaffCreditRPC(Phase107CreditRPC):
    prefix = "pbhs_staff_luna_"
    worker_header = "X-PBHS-Staff-Luna-Worker"

    def __init__(self, db, worker_token, job_id):
        super().__init__(db, worker_token)
        self.job_id = job_id

    def scope(self, digest=None):
        response = self._call("scope", {"bound_job": self.job_id, "bound_digest": digest})
        if type(response) is not bool:
            raise ValueError("The staff conversion decision was not confirmed")
        return response

    def settle(self, body):
        return super().settle({**body, "bound_job": self.job_id})


class RollingRequestLedger:
    """One request identity, never a retry token. The database commits before POST."""

    synthetic = False

    def __init__(self, rpc, *, job, source_digest, item, purpose, request_digest, persist_receipt):
        self.rpc, self.bound_trial_job_id, self.source_digest = rpc, job, source_digest
        self.item, self.purpose, self.request_digest = item, purpose, request_digest
        self.persist_receipt = persist_receipt

    def _confirm(self, operation, body):
        try:
            if operation(body) is not True:
                raise ValueError("Missing transactional credit acknowledgement")
        except Exception:
            raise ProviderError("OPENAI_ROLLING_CREDIT_DENIED", "The rolling credit approval could not be committed.") from None

    def reserve(self, stage, request_ceiling_nusd):
        if stage != self.purpose:
            raise ProviderError("OPENAI_ROLLING_CREDIT_DENIED", "The request purpose differs from its approval.")
        self._confirm(self.rpc.claim, {
            "bound_job": self.bound_trial_job_id, "bound_digest": self.source_digest,
            "item_key": self.item, "request_purpose": self.purpose, "body_digest": self.request_digest,
            "proposed": request_ceiling_nusd,
        })
        return request_ceiling_nusd

    def finish(self, reserved, receipt):
        usage, provider_id = receipt.get("usage") or {}, receipt.get("response_id")
        verified = (receipt.get("usage_verified") is True and receipt.get("service_tier") == "default"
                    and isinstance(provider_id, str)
                    and bool(re.fullmatch(r"resp_[A-Za-z0-9_-]+", provider_id))
                    and type(usage.get("estimated_cost_nusd")) is int
                    and type(usage.get("estimated_upper_cost_nusd")) is int
                    and 0 <= usage["estimated_cost_nusd"] <= usage["estimated_upper_cost_nusd"] <= reserved)
        record = {
            "schema_version": 1,
            "job_id": self.bound_trial_job_id,
            "source_sha256": self.source_digest,
            "item": self.item,
            "purpose": self.purpose,
            "request_digest": self.request_digest,
            "reserved_nusd": reserved,
            "model": receipt["model"],
            "service_tier": receipt.get("service_tier"),
            "provider_response_id": provider_id,
            "provider_status": receipt["status"],
            "usage": usage,
            "usage_verified": verified,
            "pricing_nusd_per_token": {
                "input": INPUT_RATE, "cached_input": CACHED_RATE,
                "cache_write": CACHE_WRITE_RATE, "output": OUTPUT_RATE,
            },
            "priced_nusd": usage["estimated_cost_nusd"] if verified else None,
            "conservative_nusd": usage["estimated_upper_cost_nusd"] if verified else reserved,
            "settlement_status": "verified" if verified else "uncertain",
        }
        audit_digest = digest(record)
        try:
            self.persist_receipt({"receipt": record, "audit_digest": audit_digest})
        except Exception:
            raise ProviderError(
                "OPENAI_RECEIPT_NOT_RETAINED", "The private financial receipt could not be confirmed. The full reservation remains outstanding.",
            ) from None
        self._confirm(self.rpc.settle, {
            "item_key": self.item, "request_purpose": self.purpose, "is_verified": verified,
            "is_readable": verified and receipt["status"] == "success",
            "provider_id": provider_id if verified else None,
            "priced_nusd": usage["estimated_cost_nusd"] if verified else None,
            "upper_nusd": usage["estimated_upper_cost_nusd"] if verified else None,
            "receipt_digest": audit_digest,
        })
