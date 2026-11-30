from __future__ import annotations

import copy

from PIL import Image

from engine.src.memo_engine.diagram_presentation import render_binary_tree, verified_binary_tree
from engine.src.memo_engine.metadata import extract_assessment_month, extract_source_metadata
from engine.src.memo_engine.presentation import present_memo
from engine.src.memo_engine.renderer import _descriptor, _figure_display_crop, _math_display_parts, _prepare_latex


def _equation(latex, *, confirmed=False):
    return {
        "type": "math", "math": {"canonical_latex": latex, "source_text": latex},
        "warnings": ["TEACHER_MATH_SOURCE"] if confirmed else [],
    }


def _item(*blocks):
    return {
        "alternatives": [{
            "blocks": list(blocks),
            "marking_points": [{
                "type": "consistent_accuracy", "count": 2, "descriptor": "Use the previous value",
                "consistent_accuracy": {"enabled": True, "dependency_item_ids": ["i_20_1"]},
                "acceptable_variants": ["Equivalent exact fraction"], "applies_to_block_ids": ["source-proof"],
            }],
        }],
    }


def _display(*items):
    memo = {"questions": [{"items": list(items)}]}
    original = copy.deepcopy(memo)
    rendered = present_memo(memo)
    assert memo == original
    return rendered["questions"][0]["items"]


def _expressions(item):
    return [block["math"]["canonical_latex"] for block in item["alternatives"][0]["blocks"]]


def test_rejoin_only_exactly_equal_numeric_working():
    median = _item(_equation("m=4.5"), _equation(r"\frac{4+5}{2}"))
    counting = _item(_equation(r"4\times3\times2=\frac{4!}{1!}"), _equation("24"))
    contradictory = _item(_equation(r"4\times3=12"), _equation("11"))
    rounded = _item(_equation(r"m=1.3"), _equation(r"\frac{4}{3}"))
    a, b, c, d = _display(median, counting, contradictory, rounded)
    assert _expressions(a) == [r"m=\frac{4+5}{2}=4.5"]
    assert _expressions(b) == [r"4\times3\times2=\frac{4!}{1!}=24"]
    assert _expressions(c) == _expressions(contradictory)
    assert _expressions(d) == _expressions(rounded)
    assert a["alternatives"][0]["marking_points"] == median["alternatives"][0]["marking_points"]


def test_reuse_teacher_variable_only_for_the_matching_substitution():
    formula = _item(_equation("R=1.25H-3", confirmed=True))
    substitution = _item(_equation("y=1,25(8)-3"), _equation("y=7"))
    other_formula = _item(_equation("y=1,25(8)+3"), _equation("y=13"))
    other_choice = _item(_equation("y=1,25(8)-3", confirmed=True), _equation("y=7", confirmed=True))
    assert _expressions(_display(formula, substitution)[1]) == ["R=1,25(8)-3=7"]
    assert _expressions(_display(formula, other_formula)[1]) == ["y=1,25(8)+3=13"]
    assert _expressions(_display(formula, other_choice)[1]) == _expressions(other_choice)


def test_native_transport_keeps_prose_numbers_and_unrelated_slashes():
    assert _prepare_latex(r"\bar{v}=1.25") == r"\overline{v}=1{,}25"
    assert _prepare_latex(r"n=1/4=0.25") == r"n=\frac{1}{4}=0{,}25"
    assert _prepare_latex(r"\text{Version 1.25; ratio=1/4=x}") == r"\text{Version 1.25; ratio=1/4=x}"
    assert _prepare_latex(r"\frac{6!}{2!2!}") == r"\frac{6!}{2!\times 2!}"
    assert _prepare_latex("x=a/b+c") == "x=a/b+c"
    assert _math_display_parts(_equation(r"2+3=5\therefore x\text{ is equal to }y")) == [
        ("math", "2+3=5"), ("text", "\n∴ x is equal to y"),
    ]


def test_descriptor_cleanup_requires_confirmation_and_preserves_award_conditions():
    draft = {"type": "method", "count": 2, "descriptor": "Proposed: Substitute and simplify."}
    assert _descriptor(draft).startswith("Proposed:")
    assert _descriptor({**draft, "correction_origin": {"correction_id": "confirmed"}}) == "Substitute and simplify."
    final = {**draft, "descriptor": "State the sign. Withhold this mark if no conclusion is stated.",
             "marking_provenance": {"origin": "constructed_verified", "verification_id": "verified"}}
    assert _descriptor(final) == final["descriptor"]
    ca = {"type": "consistent_accuracy", "descriptor": "Correct answer: 42",
          "consistent_accuracy": {"enabled": True, "dependency_item_ids": ["i_previous"]}}
    assert _descriptor(ca) == "Correct follow-through (model result 42) (CA)"
    assert ca["consistent_accuracy"]["dependency_item_ids"] == ["i_previous"]
    verified_ca = {**ca, "descriptor": "Determine the coefficient (as shown in the teacher’s working) (CA) (CA from 4.1.1)",
                   "marking_provenance": {"origin": "constructed_verified", "verification_id": "verified"}}
    assert _descriptor(verified_ca) == "Determine the coefficient (CA from 4.1.1)"
    model_example = ("Probability of taking both, using 13 students out of 25. "
                     "(Allow the explicitly annotated CA for a valid result consequential on "
                     "the student's intersection entry in 12.2.) (CA from 12.2)")
    assert _descriptor({**verified_ca, "descriptor": model_example}) == (
        "Probability of taking both from the learner’s intersection entry (CA from 12.2)"
    )
    multi_dependency = model_example.replace("CA from 12.2", "CA from 12.3")
    assert _descriptor({**verified_ca, "descriptor": multi_dependency}) == multi_dependency


def test_rendering_omits_interpreter_observations_and_keeps_marking_instructions():
    def note(text):
        return {"type": "prose", "text": f"Note — {text}", "source_content_role": "visual_answer",
                "visual_evidence_ids": ["original-source"]}

    observation = note("The four pink ticks are clearly visible.")
    instruction = note("If the answer lacks a conclusion, deduct one mark.")
    no_penalty = note("Do not deduct a mark for an equivalent fraction.")
    teacher_instructions = {"type": "prose", "text": "Note — The common factor must be nonzero."}
    working = _equation("x=0")
    verified = {**_item(working, observation, instruction, no_penalty, teacher_instructions),
                "primary_source_proof": {"verified": True}}
    unverified = _item(observation)
    display, unchanged = _display(verified, unverified)
    assert display["alternatives"][0]["blocks"] == [working, instruction, no_penalty, teacher_instructions]
    assert unchanged["alternatives"][0]["blocks"] == [observation]


def test_verified_probability_tree_has_all_edges_and_retains_original_evidence():
    observation = {
        "evidence_id": "tree", "kind": "diagram_entry", "confidence": 0.96,
        "association_status": "owned", "rendered_asset_ref": "crop",
        "normalized_math": "P(H)=0.4, P(H')=0.6, P(T|H)=0.2, P(T'|H)=0.8, P(T|H')=0.9, P(T'|H')=0.1",
        "transcription": "Tree diagram 40%, 60%, 20%, 80%, 90%, 10%",
    }
    duplicate = {"evidence_id": "dup", "kind": "teacher_comment", "association_status": "owned",
                 "rendered_asset_ref": "crop", "transcription": "80%"}
    group = {"visual_evidence_ids": ["tree"], "rendered_asset_ref": "crop"}
    tree = verified_binary_tree(group, [observation, duplicate])
    assert tree["duplicate_visual_evidence_ids"] == ["dup"]
    assert tree["branches"]["H'"] == {"T": "0.9", "T'": "0.1"}
    assert render_binary_tree(tree).startswith(b"\x89PNG\r\n")
    assert verified_binary_tree(group, [{**observation, "transcription": "Tree diagram 40%, 60%"}]) is None
    assert verified_binary_tree(group, [{**observation, "normalized_math": observation["normalized_math"].replace("0.8", "0.7")}]) is None
    shown, = _display(_item(
        {"type": "figure", "figure": {"binary_probability_tree": tree}},
        {"type": "prose", "text": "80%", "visual_evidence_ids": ["dup"]},
        {"type": "prose", "text": "80%", "visual_evidence_ids": ["other"]},
    ))
    assert [row["type"] for row in shown["alternatives"][0]["blocks"]] == ["figure", "prose"]


def test_display_crop_stays_within_confirmed_ownership():
    image = Image.new("RGB", (200, 200))
    figure = {"preservation_method": "source_crop", "visual_evidence_ids": ["diagram"],
              "crop_bounds": [10, 20, 110, 120], "owned_bbox": [20, 30, 100, 110],
              "evidence_bbox_union": [21, 40, 95, 99]}
    assert _figure_display_crop(image, figure) == (20, 24, 180, 174)
    assert _figure_display_crop(image, {**figure, "teacher_confirmed_crop": True}) == (22, 40, 170, 158)
    assert _figure_display_crop(image, {**figure, "evidence_bbox_union": [11, 40, 95, 99]}) is None


def test_assessment_date_and_spelling_come_from_the_source_header():
    cover = "FORM 2 MATHEMATICS STANDARDIZED TEST\nMay 2028\nQUESTION 1\nJUNE 2028"
    assert extract_assessment_month(cover, 2028) == "MAY"
    assert extract_assessment_month(cover, 2027) is None
    assert extract_assessment_month("MAY 2028\nJUNE 2028", 2028) is None
    assert extract_source_metadata(cover)[0]["exam_type"] == "STANDARDISED TEST"
