from __future__ import annotations

import copy

import pytest

from engine.src.memo_engine.simple_guideline import CHECKS, compile_guideline, display_latex, evaluate, project


PACKET = {"question": "8.3", "allocation": 2, "crop_sha256": "digest",
          "prior_family_context": [{"question": "8.1"}, {"question": "8.2"}]}


def guideline():
    return {
        "decision": "complete", "explanation": "", "source_notes": [],
        "routes": [{"heading": "Original method", "lines": [{
            "text": "x = 2 or x = 3", "latex": r"x=2\quad\text{or}\quad x=3",
            "awards": [
                {"code": "A", "criterion": "Correct first solution", "condition": "",
                 "from_questions": [], "source_note": ""},
                {"code": "CA", "criterion": "Correct second solution", "condition": "Follow through from earlier roots.",
                 "from_questions": ["8.1", "8.2"], "source_note": "CA"},
            ],
        }]}],
    }


def review(revision=None):
    return {"decision": "corrected" if revision else "approved", "explanation": "",
            "revision": revision, **dict.fromkeys(CHECKS, True)}


def test_continued_equality_is_one_method_but_explicit_alternative_is_not_joined():
    authored = guideline()
    source = authored["routes"][0]
    first, second = source["lines"][0]["awards"]
    authored["routes"] = [
        {"heading": "Group", "lines": [{"text": "x² − 9 = x² − 3²", "latex": "x^2-9=x^2-3^2", "awards": [first]}]},
        {"heading": "Finish factoring", "lines": [{"text": "= (x − 3)(x + 3)", "latex": "=(x-3)(x+3)", "awards": [second]}]},
    ]
    compiled, issues = compile_guideline(authored, PACKET)
    assert not issues and len(compiled["routes"]) == 1
    assert [line["latex"] for line in compiled["routes"][0]["lines"]] == ["x^2-9=x^2-3^2", "=(x-3)(x+3)"]
    authored["routes"][1]["heading"] = "Alternative"
    assert compile_guideline(authored, PACKET)[1] == ["route_marks_differ_from_print"]


def test_numerically_wrong_revision_keeps_correct_primary_for_independent_check():
    original = guideline()
    first, second = original["routes"][0]["lines"][0]["awards"]
    original["routes"][0]["lines"] = [
        {"text": "A=500(1.04)^3", "latex": "A=500(1.04)^3", "awards": [first]},
        {"text": "A=562.43", "latex": "A=562.43", "awards": [second]},
    ]
    bad = copy.deepcopy(original)
    bad["routes"][0]["lines"][1].update(text="A=565.00", latex="A=565.00")
    withheld = evaluate(original, lambda _: review(bad), lambda _: None, PACKET)
    assert withheld["guideline"] is None
    assert withheld["retained_primary"] == "revision_contradicts_calculated_result"

    def verify(target):
        assert target["routes"][0]["lines"][1]["latex"] == "A=562.43"
        return review()

    result = evaluate(original, lambda _: review(bad), verify, PACKET)
    assert result["guideline"] is not None and not result["issues"]


@pytest.mark.parametrize(("source", "expected"), [
    (r"3<-x\le7\quad\Rightarrow\quad-7\le x<-3", r"3<-x\leq7 \Rightarrow -7\leq x<-3"),
    (r"\therefore\quad12+2x=3x+14", r"\therefore 12+2x=3x+14"),
    (r"x\in\mathbb{R},\quad x\ne0", r"x\inℝ, x\neq0"),
    (r"x=0\ne1", r"x=0\neq1"),
    (r"\nefarious{1}", None),
])
def test_standard_mathematical_notation_accepts_compact_control_words(source, expected):
    assert display_latex(source) == expected


def test_independent_moderator_gets_draft_before_technical_validation():
    authored = guideline()
    authored["routes"][0]["lines"][0]["latex"] = r"x=\unknown{2}"
    corrected = guideline()
    called = []

    def moderate(value):
        assert value == authored
        called.append("moderation")
        return {**review(corrected), "conditions_preserved": False}

    def verify(value):
        assert value["routes"][0]["lines"][0]["latex"] == r"x=2 \text{or} x=3"
        called.append("verification")
        return review()

    result = evaluate(authored, moderate, verify, PACKET)
    assert called == ["moderation", "verification"]
    assert result["issues"] == [] and result["guideline"]


def test_latex_only_and_local_follow_through_compile_without_a_self_dependency():
    draft = guideline()
    line = draft["routes"][0]["lines"][0]
    line["text"] = ""
    line["awards"][0]["from_questions"] = ["8.3"]
    line["awards"][1]["from_questions"] = ["8.3", "8.2", "8.2"]
    compiled, issues = compile_guideline(draft, PACKET)
    assert issues == []
    compiled_line = compiled["routes"][0]["lines"][0]
    assert compiled_line["text"] == compiled_line["latex"]
    assert compiled_line["awards"][0]["from_questions"] == []
    assert compiled_line["awards"][1]["from_questions"] == ["8.2"]


def test_one_source_line_supports_distinct_awards_and_two_external_ca_dependencies():
    normalized, issues = compile_guideline(guideline(), PACKET)
    assert not issues
    original = {"question_id": "8.3", "printed_marks": 2, "source_page": 4, "source_region_asset": "crop.png",
                "mark_points": []}
    projected = project(original, PACKET, normalized, {"moderation": review()})
    first, second = projected["mark_points"]
    assert first["solution_evidence_ids"] == second["solution_evidence_ids"]
    assert first["criterion_id"] != second["criterion_id"]
    assert "CA from 8.1" in second["descriptor"] and "CA from 8.2" in second["descriptor"]
    assert not original["mark_points"]


def test_alternatives_can_repeat_shared_working_without_double_counting_or_reusing_a_wrong_reference():
    authored = guideline()
    route = authored["routes"][0]
    common = {"latex": "x^2-5x+6=0", "text": "x²−5x+6=0", "awards": []}
    route["lines"].insert(0, common)
    other = copy.deepcopy(route)
    other["heading"] = "Alternative method"
    other["lines"].insert(1, {"latex": "(x-2)(x-3)=0", "text": "(x−2)(x−3)=0", "awards": []})
    authored["routes"].append(other)
    normalized, issues = compile_guideline(authored, PACKET)
    assert not issues and len(normalized["routes"]) == 2
    bad = copy.deepcopy(authored)
    bad["routes"][1]["lines"][-1]["awards"][-1]["from_questions"].append("9.1")
    assert compile_guideline(bad, PACKET)[1] == ["ca_question_outside_source_context"]
    other["lines"][-1]["awards"].append(copy.deepcopy(other["lines"][-1]["awards"][0]))
    assert compile_guideline(authored, PACKET)[1] == ["empty_or_duplicate_award", "route_marks_differ_from_print"]


def test_projection_preserves_the_owned_figure_and_keeps_advisory_notes_out_of_awards():
    authored = guideline()
    authored["source_notes"] = ["The excluded value remains outside the domain."]
    normalized, issues = compile_guideline(authored, PACKET)
    assert not issues
    figure = {"asset_id": "owned", "reliable": True, "visual_evidence_ids": ["source"]}
    original = {"question_id": "8.3", "printed_marks": 2, "source_page": 4, "source_region_asset": "crop.png",
                "mark_points": [], "spatial_visual_groups": [figure]}
    with pytest.raises(ValueError, match="not verified in the owned crop"):
        project(original, PACKET, normalized, {"moderation": review()}, owned_figures={})
    projected = project(original, PACKET, normalized, {"moderation": review()}, owned_figures={"figure1": figure})
    attached = projected["spatial_visual_groups"][0]
    assert attached["visual_evidence_ids"][0] == "source"
    assert projected["primary_source_routes"][0][0] == attached["primary_step_id"]
    assert projected["visual_solution_segments"][-1]["text"].startswith("Note — ")
    assert len(projected["mark_points"]) == 2
    assert figure["visual_evidence_ids"] == ["source"]


def test_same_substitution_label_distinguishes_verified_different_functions_only():
    authored = guideline()
    substitution = {"code": "M", "criterion": "substitution", "condition": "",
                    "from_questions": [], "source_note": "substitution tick"}
    lines = [{"latex": latex, "text": "", "awards": [substitution.copy()]}
             for latex in (r"f(3)=3^2=9", r"g(3)=2(3)=6")]
    authored["routes"][0]["lines"] = lines
    result, issues = compile_guideline(authored, PACKET)
    assert not issues
    assert [line["awards"][0]["criterion"] for line in result["routes"][0]["lines"]] == [
        "substitution into f", "substitution into g",
    ]
    for latex in (r"f(3)=2(3)=6", r"2(3)=6"):
        lines[1]["latex"] = latex
        assert compile_guideline(authored, PACKET)[1] == ["empty_or_duplicate_award"]
