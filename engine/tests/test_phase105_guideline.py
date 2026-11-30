from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from engine.src.memo_engine import phase105_credit
from engine.src.memo_engine.ai_router import ProviderError
from engine.src.memo_engine.guideline_editor import bind_editor_result, equivalent_reading, question_packet, unchanged_reading
from engine.src.memo_engine.guideline_verification import CHECKS, _bind_editor_alternatives, verify_guideline
from engine.tests.test_phase85_openai import InMemoryPrivateStorage
from engine.tests.test_phase85c_guideline import CROP, inputs


def proposal():
    return {
        "decision": "verified", "checks": dict.fromkeys(CHECKS, True), "ambiguities_resolved": True,
        "reason": "", "explicit_awards": [], "readings": [],
        "criteria": [
            {"count": 1, "code": "M", "descriptor": "add the given terms", "alternative": 0,
             "links": [{"observation": "O1", "span": "2+3"}]},
            {"count": 1, "code": "A", "descriptor": "correct sum", "alternative": 0,
             "links": [{"observation": "O1", "span": "=5"}]},
        ],
    }


@pytest.mark.parametrize("defect,reason", [
    (None, None),
    ("overlap", "duplicate_award"),
    ("fabricated", "editor_source_span_unverified"),
    ("reading", "editor_readings_need_independent_check"),
    ("ownership", "editor_invalid_evidence_link"),
    ("unverified", "editor_checks_incomplete"),
    ("source_issue", "editor_source_issue"),
    ("wrong_total", "branch_total_mismatch"),
    ("grouped", None),
    ("bad_grouped", "grouped_awards_need_distinct_evidence"),
])
def test_complete_guideline_uses_existing_admission_gate(defect, reason):
    structure, normalized, visual = inputs()
    original = copy.deepcopy(visual)
    outcome = proposal()
    if defect == "overlap":
        outcome["criteria"][1]["links"][0]["span"] = "+3=5"
    elif defect == "fabricated":
        outcome["criteria"][1]["links"][0]["span"] = "=9"
    elif defect == "reading":
        outcome["readings"] = [{"observation": "O1", "transcription": "2+3=6", "normalized_math": "2+3=6"}]
    elif defect == "ownership":
        outcome["criteria"][1]["links"][0]["observation"] = "not-from-this-crop"
    elif defect == "unverified":
        outcome["checks"]["explicit_instructions"] = False
    elif defect == "source_issue":
        outcome["decision"] = "source_issue"
    elif defect == "wrong_total":
        outcome["criteria"].pop()
    elif defect in {"grouped", "bad_grouped"}:
        first, second = outcome["criteria"]
        links = first["links"] + (second["links"] if defect == "grouped" else first["links"])
        outcome["criteria"] = [{**first, "count": 2, "links": links}]

    cached = verify_guideline(copy.deepcopy(structure), normalized, visual, load_crop=lambda _: CROP,
                              verifier=lambda *_: SimpleNamespace(value={
                                  "decision": "repairable", "checks": dict.fromkeys(CHECKS, False),
                                  "ambiguities_resolved": False, "reason": "", "selected_ids": [],
                                  "criteria": [], "readings": [], "figure_bounds": [],
                              }))

    def editor(draft, record, ref, key):
        prompt, labels, explicit = question_packet(draft, {"shared_stem": "Synthetic assessment"})
        assert "Synthetic assessment" in prompt and '\"e0\"' not in prompt
        selected, reasons = bind_editor_result(draft, outcome, labels, explicit, CHECKS)
        return draft, outcome, selected, reasons

    verified = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=None,
                                cached=cached, editor=editor)
    row = next(iter(verified["items"].values()))
    assert visual == original
    if reason:
        assert reason in row["editor"]["rejection_reasons"]
        assert not row["accepted"] and not structure["questions"][0]["mark_points"]
    else:
        assert row["accepted"] and not structure["exceptions"]
        points = structure["questions"][0]["mark_points"]
        assert sum(point["count"] for point in points) == 2
        assert [span["range"] for point in points for span in point["source_award_spans"]["e0"]] == [[0, 3], [3, 5]]


class LedgerStorage(InMemoryPrivateStorage):
    def _request_json(self, method, path, *, body):
        prefix = body["prefix"] + "/"
        return [{"name": key.removeprefix(prefix)} for key in self.objects if key.startswith(prefix)]

    def download_json(self, bucket, path):
        return self.objects[path]


@pytest.mark.parametrize("before,after,same", [
    ("x²−3", "$x^{2} - 3$", True),
    (r"\left(\dfrac{a}{b}\right)", r"(\frac{a}{b})", True),
    ("1 ≤ x", r"1\leq x", True),
    ("x²−3", "x²+3", False),
    ("(x−3)(x+3)", "x²−9", False),
    (r"\pi x", r"\pix", False),
    ("P(1,2)", "P(1.2)", False),
    ("x_2", "X_2", False),
    ("do not round", "round", False),
])
def test_equivalent_readings_keep_method_signs_and_instructions(before, after, same):
    assert equivalent_reading({"transcription": before}, {"transcription": after}) is same


def test_editor_ignores_only_proved_noop_readings_with_unknown_labels():
    known = {"O1": {"transcription": "x=3", "normalized_math": "x=3"}}
    assert unchanged_reading(known, {"observation": "none", "transcription": "No changes.", "normalized_math": None})
    assert unchanged_reading(known, {"observation": "unbound", "transcription": "x = 3", "normalized_math": "x=3"})
    assert not unchanged_reading(known, {"observation": "unbound", "transcription": "x = 4", "normalized_math": "x=4"})
    assert not unchanged_reading({**known, "O2": known["O1"]},
                                 {"observation": "unbound", **known["O1"]})


def test_editor_rebases_proved_branch_labels_without_moving_cross_branch_award():
    question = {"visual_solution_segments": [
        {"text": "source step", "evidence_id": "source", "kind": "math"},
        {"text": "OR", "evidence_id": "label", "kind": "text"},
        {"text": "alternate", "evidence_id": "alternate", "kind": "math"},
    ]}
    points = [
        {"criterion_id": "old1", "category": "proposed", "alternative": 1, "solution_evidence_ids": ["source"]},
        {"criterion_id": "old2", "category": "proposed", "alternative": 2, "solution_evidence_ids": ["alternate"]},
    ]
    rebound = _bind_editor_alternatives(question, points)
    assert [row["alternative"] for row in rebound] == [0, 1]
    mismatched = [points[0], {**points[1], "solution_evidence_ids": ["source", "alternate"]}]
    assert _bind_editor_alternatives(question, mismatched) == mismatched


def test_recovery_credit_preserves_legacy_ledger_and_fails_closed(monkeypatch):
    from engine.src.memo_engine import openai_credit

    db = LedgerStorage()
    baseline = {"supervised_worst_case_nusd": 1_706_409_600, "uncertain_charges": 0, "available_trial_slots": 2}
    monkeypatch.setattr(phase105_credit, "reconcile_ledger", lambda _: baseline)
    monkeypatch.setattr(openai_credit, "reconcile_ledger", lambda _: baseline)
    # Reserve the exact earlier trial range without changing any prior receipt.
    for i in range(100, 198):
        db.objects[f"{openai_credit.LEDGER}/{i:03d}-reservation.json"] = {"historical": True}
    original = dict(db.objects)
    ledger = phase105_credit.RecoveryLedger(db, "bound", "digest", "01")
    with pytest.raises(ProviderError, match="exceeds"):
        ledger.reserve("guideline_verify", 10_000_001)
    reservations = [ledger.reserve("guideline_verify", 6_000_000) for _ in range(26)]
    assert [r.slot for r in reservations] == list(range(198, 224))
    ledger.finish(reservations[-1], {"status": "success", "usage": {"estimated_cost_nusd": 5}, "charged_budget_nusd": 5})
    extra = phase105_credit.extension_usage(db)
    assert extra["reservations"] == 24 and extra["uncertain_charges"] == 23 and extra["priced_nusd"] == 5
    assert {key: db.objects[key] for key in original} == original
    with pytest.raises(ProviderError, match="exhausted"):
        ledger.reserve("guideline_verify", 1)
    with pytest.raises(ValueError, match="approved recovery capacity"):
        phase105_credit.RecoveryLedger(db, "bound", "digest", "02")
