from __future__ import annotations

import copy
import hashlib

import pytest

from engine.src.memo_engine.canonical import build_canonical_memo
from engine.src.memo_engine.phase107_experiment import evaluate
from engine.src.memo_engine.primary_guideline import fingerprint, project_admitted, source_packet, validate_moderation, validate_proposal
from engine.src.memo_engine.semantic import interpret_semantics
from engine.tests.test_phase85b_marking import fixture


def step(identifier, text, order, latex=None):
    start = 0.04 + order * 0.1
    return {"id": identifier, "kind": "math", "text": text, "latex": latex or text,
            "bbox": [0.1, start, 0.8, start + .05], "figure_ref": None}


def note(identifier, text, order, kind="award"):
    start = .1 + order * .12
    return {"id": identifier, "text": text, "bbox": [.82, start, .95, start + .05], "kind": kind}


def award(identifier, step_id, token, code="M", *, annotation=None, earlier=None, previous=None):
    return {
        "id": identifier, "description": f"Correct {identifier}", "code": code, "purpose": "method",
        "supports": [{"step": step_id, "target": token, "occurrence": 1}],
        "annotations": [annotation] if annotation else [],
        "condition": {"kind": "consistent_accuracy" if code == "CA" else "none",
                      "preceding_steps": earlier or [], "previous_question": previous,
                      "source_annotation": annotation if code == "CA" else None,
                      "wording": "Follow through from the accepted working" if code == "CA" else ""},
    }


def proposal(steps, awards, *, notes=(), routes=None):
    return {
        "decision": "complete", "issue": "", "teacher_suggestion": "", "teacher_consequence": "",
        "steps": steps, "awards": awards, "annotations": list(notes),
        "routes": routes or [{"id": "main", "steps": [row["id"] for row in steps],
                              "awards": [row["id"] for row in awards], "alternative_annotation": None}],
    }


def moderate(document):
    return {"decision": "verified", "reason": "", "omissions": [], "method_preserved": True,
            "working_complete": True, "printed_allocation_preserved": True,
            "steps": [{"id": row["id"], "reading": row["text"], "latex": row["latex"],
                       "bbox": row["bbox"], "correct": True} for row in document["steps"]],
            "annotations": [{"id": row["id"], "reading": row["text"], "bbox": row["bbox"], "correct": True}
                            for row in document["annotations"]],
            "awards": [{"id": row["id"], "requirements": row["description"], "correct": True, "conditions_preserved": True,
                        **{key: copy.deepcopy(row[key]) for key in ("code", "supports", "annotations", "condition")},
                        "routes": [route["id"] for route in document["routes"] if row["id"] in route["awards"]]}
                       for row in document["awards"]],
            "routes": [{"id": row["id"], "method": row["id"], "coherent": True} for row in document["routes"]]}


def alternatives():
    lines = [step("opening", "x^2-25=0", 0), step("factored", "(x+5)(x-5)=0", 1),
             step("roots", "x^2=25", 2), step("result", "x=±5", 3)]
    marks = [award("setup", "opening", "x^2-25=0"), award("first", "factored", "(x+5)(x-5)"),
             award("second", "roots", "x^2=25"), award("answer", "result", "±5", "A")]
    return proposal(lines, marks, notes=[note("or", "OR", 2, "alternative")], routes=[
        {"id": "factors", "steps": ["opening", "factored", "result"], "awards": ["setup", "first", "answer"],
         "alternative_annotation": None},
        {"id": "square_root", "steps": ["opening", "roots", "result"], "awards": ["setup", "second", "answer"],
         "alternative_annotation": "or"},
    ])


def interval():
    marks = [award("bounds", "interval", "-3", "CA", annotation="carry", previous="1.1"),
             award("symbols", "interval", "≤", "A", annotation="accuracy")]
    marks[0]["supports"].append({"step": "interval", "target": "8", "occurrence": 1})
    marks[1]["supports"].append({"step": "interval", "target": "≤", "occurrence": 2})
    return proposal([step("interval", "-3 ≤ x ≤ 8", 1, r"-3\leq x\leq 8")], marks,
                    notes=[note("carry", "CA bounds", 1), note("accuracy", "A inequality signs", 2)])


def test_distinct_mathematical_targets_can_share_one_line_but_same_target_cannot():
    document = proposal(
        [step("calculation", "(x+2)(x-2)/(x-4) × (x+3)(x-4)/(x+2)", 0,
              r"\frac{(x+2)(x-2)}{x-4}\times\frac{(x+3)(x-4)}{x+2}"),
         step("final", "(x-2)(x+3)", 1)],
        [award("left_factor", "calculation", "(x+2)(x-2)"), award("reciprocal", "calculation", "×"),
         award("right_factor", "calculation", "(x+3)(x-4)"), award("simplified", "final", "(x-2)(x+3)", "A")],
    )
    assert validate_proposal(document, {"allocation": 4, "prior_family_context": []}, {}) == []
    document["awards"][1]["code"] = "A"
    document["awards"][1]["supports"] = document["awards"][0]["supports"]
    assert "duplicate_award_target" in validate_proposal(document, {"allocation": 4, "prior_family_context": []}, {})


def test_focused_ocr_repair_requires_independent_reading_and_preserves_original():
    q = {"question_id": "8.2", "source_page": 2, "source_region_asset": "focused.png", "printed_marks": 1,
         "mark_points": [], "visual_evidence": [{"transcription": "12+8=29"}]}
    document = proposal([step("addition", "12+8=20", 0)], [award("sum", "addition", "20", "A")])
    packet = {"question": "8.2", "allocation": 1, "prior_family_context": [], "crop_sha256": "synthetic"}
    review = moderate(document)
    unchanged = copy.deepcopy(q)
    dependent = copy.deepcopy(review)
    dependent["steps"][0]["reading"] = "12+8=29"
    assert project_admitted(q, document, dependent, packet, {}, proof="verified") == ["moderation_steps_evidence_differs"]
    assert q == unchanged
    assert project_admitted(q, document, review, packet, {}, proof="verified") == []
    assert q["visual_solution_segments"][0]["canonical_latex"] == "12+8=20"
    assert q["visual_evidence"] == unchanged["visual_evidence"]


def test_an_unchanged_numeric_result_does_not_license_new_mathematics_or_unverified_conditions():
    document = interval()
    packet = {"allocation": 2, "prior_family_context": [{"question": "1.1"}]}
    assert validate_proposal(document, packet, {}) == []
    assert validate_moderation(document, moderate(document)) == []
    bad = copy.deepcopy(document)
    bad["awards"][0]["condition"]["previous_question"] = "9.9"
    assert "invalid_ca_dependency" in validate_proposal(bad, packet, {})
    bad = copy.deepcopy(document)
    bad["awards"][1]["condition"] = {"kind": "withhold", "preceding_steps": [], "previous_question": None,
                                  "source_annotation": "unseen", "wording": "Withhold if the answer is not boxed"}
    assert "unsupported_marking_condition" in validate_proposal(bad, packet, {})
    bad["awards"][1]["annotations"] = []
    assert "explicit_instruction_dropped" in validate_proposal(bad, packet, {})
    review = moderate(document)
    review["steps"][0]["reading"] = "-3 < x ≤ 8"
    assert "moderation_steps_evidence_differs" in validate_moderation(document, review)
    review = moderate(document)
    review["awards"][0]["supports"] = review["awards"][1]["supports"]
    assert "moderation_award_or_route_unconfirmed" in validate_moderation(document, review)


def test_arithmetic_and_teacher_decisions_never_enter_admission_from_flags():
    document = proposal([step("addition", "4+8=11", 0)], [award("sum", "addition", "11", "A")])
    assert "mathematical_contradiction" in validate_proposal(document, {"allocation": 1, "prior_family_context": []}, {})
    document.update(decision="teacher_decision", issue="Original values contradict the printed task",
                    teacher_suggestion="Confirm the intended starting value", teacher_consequence="Updates dependent marks")
    assert validate_proposal(document, {"allocation": 1, "prior_family_context": []}, {}) == ["teacher_decision"]
    packet = {"allocation": 1, "prior_family_context": [], "crop_sha256": "source"}
    review = moderate(document)
    result = evaluate(({}, packet, {}, {}, b"synthetic", "item", "primary", "moderation ", {}),
                      editor=lambda _: (document, {}), moderator=lambda _: (review, {}),
                      checkpoint=lambda *_: None)
    assert not result["admitted"] and "teacher_review" not in result
    review.update(decision="teacher_decision", reason="The written and printed values conflict.")
    result = evaluate(({}, packet, {}, {}, b"synthetic", "item", "primary", "moderation ", {}),
                      editor=lambda _: (document, {}), moderator=lambda _: (review, {}),
                      checkpoint=lambda *_: None)
    assert not result["admitted"] and result["teacher_review"]["crop_sha256"] == "source"


def test_shared_steps_are_stored_once_and_canonical_only_counts_one_alternative():
    structure, normalized, visual = fixture()
    normalized["content"]["pages"][0]["effective_text"] = normalized["content"]["pages"][0]["effective_text"].replace("(2)", "(3)").replace("TOTAL: 2", "TOTAL: 3")
    q = structure["questions"][0]
    crop = b"fixture-verified-source-region"
    q.update(printed_marks=3, source_region_asset="internal/visual/synthetic.png")
    visual["assets"] = [{"path": q["source_region_asset"], "page": 1, "question_refs": ["1.1"],
                         "sha256": hashlib.sha256(crop).hexdigest()}]
    packet, figures, _ = source_packet(q, structure, normalized, visual, crop)
    with pytest.raises(ValueError, match="exact owned source"):
        source_packet(q, structure, normalized, visual, b"wrong crop")
    document, events = alternatives(), []
    review = moderate(document)
    bad = copy.deepcopy(document)
    bad["routes"][1]["awards"] = ["setup", "first", "answer"]
    assert "award_linked_to_wrong_alternative" in validate_proposal(bad, packet, figures)
    result = evaluate((q, packet, figures, {}, crop, "item", "prompt", "moderation prompt ", {}),
                      editor=lambda _: (document, {}), moderator=lambda _: (review, {}),
                      checkpoint=lambda phase, record: events.append((phase, record)))
    assert result["admitted"], result
    assert len(q["visual_solution_segments"]) == 4 and len(q["primary_source_routes"]) == 2
    assert [stage for stage, _ in events] == ["primary", "moderation"]
    assert events[1][1]["proposal_digest"] == fingerprint(document)
    canonical, validation, _ = build_canonical_memo(
        {"id": normalized["job_id"], "source_filename": "fixture.pdf", "source_mime": "application/pdf"},
        {"source": {"sha256": "synthetic", "detected_kind": "pdf", "detected_mime": "application/pdf", "size_bytes": 1}},
        normalized, structure, interpret_semantics(structure), b"%PDF-synthetic",
    )
    item = canonical["questions"][0]["items"][0]
    assert len(item["alternatives"]) == 2 and item["marks"]["computed"] == canonical["totals"]["computed"] == 3
    assert all(alt["marks_computed"] == 3 and all(mark["applies_to_block_ids"] for mark in alt["marking_points"])
               for alt in item["alternatives"])
    assert validation["handoff_ready"], validation
    normalized["content"]["pages"][0]["effective_text"] = normalized["content"]["pages"][0]["effective_text"].replace("TOTAL: 3", "TOTAL: 4")
    blocked, validation, _ = build_canonical_memo(
        {"id": normalized["job_id"], "source_filename": "fixture.pdf", "source_mime": "application/pdf"},
        {"source": {"sha256": "synthetic", "detected_kind": "pdf", "detected_mime": "application/pdf", "size_bytes": 1}},
        normalized, structure, interpret_semantics(structure), b"%PDF-synthetic",
    )
    assert blocked["status"] != "render_ready" and not validation["handoff_ready"]
