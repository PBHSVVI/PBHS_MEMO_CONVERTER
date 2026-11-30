from types import SimpleNamespace

import pytest

from engine.src.memo_engine import phase106_recovery as recovery
from engine.src.memo_engine.ai_router import ProviderError
from engine.src.memo_engine.guideline_editor import kept_explicit_awards
from engine.tests.test_phase105_guideline import LedgerStorage


def test_explicit_acknowledgements_accept_noop_or_spacing_without_ignoring_real_requirements():
    assert kept_explicit_awards(["None."], {})
    assert kept_explicit_awards([" e1 "], {"E1": {}})
    assert not kept_explicit_awards(["None."], {"E1": {}})
    assert not kept_explicit_awards(["E1"], {})
    assert not kept_explicit_awards(["E1", "E1"], {"E1": {}})


def test_followup_reservations_are_independent_of_prior_settlements(monkeypatch):
    db = LedgerStorage()
    finance = {"uncertain_or_outstanding": 0, "remaining_existing_trial_slots": 0, "base_trial_requests": 100,
               "phase105_extension_requests": 24, "proposed_policy_worst_nusd": 1_988_409_600}
    monkeypatch.setattr(recovery, "financial_inventory", lambda _: finance)
    trial = SimpleNamespace(source_sha256="digest")
    ledger = recovery.FollowupLedger(db, trial, "bound", "101")
    with pytest.raises(ProviderError):
        ledger.reserve("guideline_verify", 6_000_001)
    for slot in range(224, 231):
        reservation = ledger.reserve("guideline_verify", 6_000_000)
        assert reservation.slot == slot
        ledger.finish(reservation, {"status": "success", "usage": {"estimated_cost_nusd": 5}, "charged_budget_nusd": 5})
    with pytest.raises(ProviderError):
        ledger.reserve("guideline_verify", 1)
    with pytest.raises(ValueError):
        recovery.FollowupLedger(db, trial, "bound", "102")
    inventory = recovery.followup_usage(db)
    assert inventory["reservations"] == 7 and inventory["uncertain_charges"] == 0 and inventory["priced_nusd"] == 35


@pytest.mark.parametrize("flag,value", [("uncertain_or_outstanding", 1), ("proposed_policy_worst_nusd", 2_000_000_001)])
def test_followup_rejects_unsettled_or_over_budget_trial(monkeypatch, flag, value):
    finance = {"uncertain_or_outstanding": 0, "remaining_existing_trial_slots": 0, "base_trial_requests": 100,
               "phase105_extension_requests": 24, "proposed_policy_worst_nusd": 1_988_409_600}
    finance[flag] = value
    monkeypatch.setattr(recovery, "financial_inventory", lambda _: finance)
    with pytest.raises(ValueError):
        recovery.require_followup_capacity(LedgerStorage())


def test_followup_uses_proposed_reading_as_evidence_to_check_without_replacing_figure():
    original = {"evidence_id": "e1", "kind": "answer", "transcription": "x=1"}
    diagram = {"evidence_id": "e2", "kind": "diagram_entry", "transcription": "axis"}
    candidate = {"observations": [original, diagram], "solution_ids": ["e1", "e2"]}
    revised = recovery._followup_candidate(candidate, {"readings": [
        {"observation": "O1", "transcription": "x=2", "normalized_math": "x=2"},
        {"observation": "O2", "transcription": "a different axis", "normalized_math": None},
    ]}, {"O1": original, "O2": diagram})
    assert revised["observations"][0]["transcription"] == "x=2"
    assert candidate["observations"][0]["transcription"] == "x=1"
    assert revised["observations"][1] == diagram
