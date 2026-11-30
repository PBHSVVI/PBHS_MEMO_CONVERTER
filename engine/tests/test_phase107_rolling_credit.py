from __future__ import annotations

import pytest

from engine.src.memo_engine.ai_router import ProviderError
from engine.src.memo_engine.openai_adapter import OpenAIInterpreter
from engine.src.memo_engine.openai_credit import MODEL
from engine.src.memo_engine.phase106_recovery import financial_inventory
from engine.src.memo_engine.primary_guideline import proposal_schema
from engine.src.memo_engine.rolling_credit import RollingRequestLedger, _account_objects, digest
from engine.tests.test_phase85_openai import _env, _request


def test_historical_amounts_are_mutually_exclusive_and_unknown_charges_hold_full_reservation():
    def reservation(cap):
        return {"model": MODEL, "stage": "guideline_verify", "request_ceiling_nusd": cap}

    records = {
        "000-reservation.json": reservation(5000), "001-reservation.json": reservation(4000),
        "002-reservation.json": reservation(3000),
        "000-receipt.json": {"model": MODEL, "stage": "guideline_verify", "charged_budget_nusd": 700,
                             "usage": {"input_tokens": 2, "output_tokens": 1, "cache_write_tokens": 0,
                                       "estimated_cost_nusd": 700}},
        "001-receipt.json": {"model": MODEL, "stage": "guideline_verify", "charged_budget_nusd": 100,
                             "usage": {"input_tokens": 1, "output_tokens": 1, "cache_write_tokens": 0,
                                       "estimated_cost_nusd": 100}},
    }
    report = _account_objects(records, dict.fromkeys(range(4), 10_000))
    assert report["settled_upper_nusd"] == report["priced_nusd"] == 700
    assert report["outstanding_nusd"] == 3000 and report["uncertain_nusd"] == 4000
    assert report["unbooked_headroom_nusd"] == 10_000
    with pytest.raises(ValueError, match="without credit reservation"):
        _account_objects({"000-receipt.json": records["000-receipt.json"]}, {0: 10_000})


def test_missing_transaction_service_denies_provider_post(monkeypatch):
    from engine.src.memo_engine import openai_adapter

    def unavailable():
        raise OSError("no accounting service")

    def unexpected(*args, **kwargs):
        pytest.fail("A provider POST must not precede durable credit acknowledgement")

    job = "bound"
    ledger = RollingRequestLedger(unavailable, job=job, source_digest="source", item="item",
                                  purpose="primary", request_digest="request", persist_receipt=unexpected)
    env = {**_env(), "MEMO_LUNA_BOUND_JOB": job}
    monkeypatch.setattr(openai_adapter.urllib.request, "urlopen", unexpected)
    with pytest.raises(ProviderError, match="approval could not be committed"):
        OpenAIInterpreter(ledger, env, job_id=job).primary_guideline(
            "primary", "synthetic", proposal_schema(), _request().crop_bytes, "image/png", deadline=10**12,
        )


@pytest.mark.parametrize("persistence_fails", [False, True])
def test_private_financial_receipt_precedes_verified_settlement(monkeypatch, persistence_fails):
    events = []

    def persist(record):
        events.append(("private", record))
        if persistence_fails:
            raise OSError("no private storage access")

    ledger = RollingRequestLedger(lambda: None, job="bound", source_digest="source", item="item",
                                  purpose="primary", request_digest="request", persist_receipt=persist)
    monkeypatch.setattr(ledger, "_call", lambda statement, args: events.append((statement, args)))
    receipt = {"model": MODEL, "stage": "primary", "service_tier": "default", "status": "success",
               "response_id": "resp_Synthetic", "usage_verified": True,
               "usage": {"input_tokens": 2, "output_tokens": 1, "estimated_cost_nusd": 700,
                         "estimated_upper_cost_nusd": 750}}
    if persistence_fails:
        with pytest.raises(ProviderError, match="full reservation remains outstanding"):
            ledger.finish(1000, receipt)
        assert len(events) == 1
    else:
        ledger.finish(1000, receipt)
        assert events[1][0].startswith("SELECT memo_credit.settle")
        assert events[1][1][-1] == events[0][1]["audit_digest"]
        assert events[1][1][2:7] == (True, True, "resp_Synthetic", 700, 750)
    assert events[0][0] == "private"
    stored = events[0][1]
    assert stored["audit_digest"] == digest(stored["receipt"])
    assert stored["receipt"]["pricing_nusd_per_token"] == {
        "input": 100, "cached_input": 10, "cache_write": 125, "output": 500,
    }
    assert stored["receipt"]["reserved_nusd"] == 1000
    assert stored["receipt"]["settlement_status"] == "verified"


def test_phase106_rollup_includes_followup_extension(monkeypatch):
    from engine.src.memo_engine import phase106_recovery

    monkeypatch.setattr(phase106_recovery, "reconcile_ledger", lambda _: {
        "priced_nusd": 111_657_000, "accounted_upper_nusd": 111_657_000, "uncertain_charges": 0,
        "trial_reservations": 100, "available_trial_slots": 0, "supervised_worst_case_nusd": 1_706_409_600,
    })
    monkeypatch.setattr(phase106_recovery, "extension_usage", lambda _: {
        "priced_nusd": 34_019_600, "accounted_upper_nusd": 34_019_600, "uncertain_charges": 0, "reservations": 24,
    })
    monkeypatch.setattr(phase106_recovery, "followup_usage", lambda _: {
        "priced_nusd": 10_043_400, "accounted_upper_nusd": 10_043_400, "uncertain_charges": 0,
        "reservations": 7, "claimed": True,
    })
    report = financial_inventory(object())
    assert report["cumulative_priced_nusd"] == report["receipt_upper_nusd"] == 155_720_000
    assert report["phase106_extension_requests"] == 7 and report["policy_worst_nusd"] == 1_988_409_600
