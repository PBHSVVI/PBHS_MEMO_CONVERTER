import pymupdf
import pytest

from engine.src.memo_engine.ai_router import ProviderError
from engine.src.memo_engine.canonical import _blocks_from_segments
from engine.src.memo_engine.corrections import apply_confirmed_corrections
from engine.src.memo_engine.luna_conversion import (
    CONVERTER_ISSUE, TEACHER_DECISION, SourceGuidelineConverter, _admission_packet, _exception, _expanded_source,
    _figure_decision, _figure_expected, _group_questions, _schemas,
)
from engine.src.memo_engine.semantic import build_semantic_plan


def test_source_groups_preserve_neighbouring_questions_and_split_only_large_families():
    source = [{"question_id": f"{major}.{item}"} for major, length in ((3, 4), (4, 4), (19, 14))
              for item in range(1, length + 1)]
    groups = _group_questions(source)
    assert [len(group) for group in groups] == [8, 12, 2]
    assert [row for group in groups for row in group] == source


def test_only_an_independently_identified_source_decision_reaches_the_teacher():
    item = {"question_id": "8.2", "source_block_index": 3}
    asset = {"path": "internal/visual/regions/owned.png", "page": 2}
    proposed = {"decision": "teacher_decision", "explanation": "Confirm the tick at the conclusion.",
                "routes": [{"lines": [{"text": "The first quantity is greater."}]}]}
    assert _exception(item, asset, {"primary": proposed, "moderation": {"decision": "corrected"}})["category"] == CONVERTER_ISSUE
    review = {"decision": "teacher_decision", "explanation": "The last printed mark is missing a visible tick."}
    result = _exception(item, asset, {"primary": proposed, "moderation": review})
    assert result["category"] == TEACHER_DECISION
    assert result["suggestions"][0]["rendered_asset_ref"] == asset["path"]
    assert result["suggestions"][0]["clarification"]["routes"] == proposed["routes"]


def test_ca_context_includes_earlier_owned_crops_from_the_same_request():
    packet = {"prior_family_context": [{"question": "8.11"}]}
    result = _admission_packet("8.12", dict.fromkeys(["7.9", "8.2", "8.11", "8.12", "8.13"], packet))
    assert result["prior_family_context"] == [{"question": "8.11"}, {"question": "8.2"}]
    assert packet["prior_family_context"] == [{"question": "8.11"}]


def test_figure_replacement_requires_independent_approval_of_the_revised_bounds():
    draft = {"figure_bounds": [100, 200, 450, 800]}
    review = {"figure_verified": False, "corrected_figure_bounds": [75, 200, 450, 850]}
    assert _figure_decision(draft, review, lambda: {"review": {"decision": "approved"}, "figure_verified": True}) == (
        [75, 200, 450, 850], True,
    )
    assert _figure_decision(draft, review, lambda: {"review": {"decision": "approved"}, "figure_verified": False}) == (
        [75, 200, 450, 850], False,
    )
    assert _figure_decision(draft, review, lambda: {"review": {"decision": "rejected"}, "figure_verified": True}) == (
        [75, 200, 450, 850], False,
    )


def test_shared_parent_figure_has_no_mark_scheme_and_expansion_excludes_adjacent_labels():
    schema = _schemas(["8.2.1"], ["8.2"])
    assert set(schema["primary"]["properties"]["8.2"]["properties"]) == {"figure_bounds"}
    assert set(schema["verification"]["properties"]["8.2"]["properties"]) == {"figure_verified"}
    with pymupdf.open() as document:
        page = document.new_page(width=300, height=450)
        page.draw_line((70, 90), (230, 305))
        source = document.tobytes()
    asset = {"page": 1, "question_refs": ["8.2"], "page_bbox": [0, 0, 300, 450],
             "render_bbox": [0, 90, 300, 300]}
    sibling = {"source_page": 1, "question_id": "8.2.1", "source_label_bbox": [12, 306, 20, 312]}
    expanded, image = _expanded_source(source, asset, [sibling])
    assert expanded["render_bbox"] == [0, 54, 300, 336]
    assert expanded["owned_bbox"] == [0, 78, 300, 306]
    assert expanded["size_bytes"] == len(image) and image.startswith(b"\x89PNG")


def test_explicit_figure_requests_cannot_be_dropped_by_a_null_proposal():
    assert _figure_expected({"source_line": "Give your solution on a number line."})
    assert _figure_expected({"source_line": "Sketch the graph of f on the axes."})
    assert _figure_expected({"context_only": True, "source_line": "The graphs shown below are used in the following items."})
    assert not _figure_expected({"source_line": "Calculate the gradient of the graph."})


def test_incomplete_moderation_does_not_reuse_its_reservation_on_revalidation():
    converter = SourceGuidelineConverter.__new__(SourceGuidelineConverter)
    records, calls = {}, []

    def incomplete(**kwargs):
        calls.append(kwargs["stage"])
        raise ProviderError("OPENAI_INCOMPLETE", "Response reached its output limit.")

    converter._ask = incomplete
    for _ in range(2):
        with pytest.raises(ProviderError) as error:
            converter._cached_request("group", "moderation", "Check", {}, (), records.get, records.__setitem__)
        assert error.value.code == "OPENAI_INCOMPLETE"
    assert calls == ["moderation"]


def test_confirmed_source_scheme_replays_without_reclassifying_explicit_accuracy():
    question = {"question_id": "8.2", "path": [8, 2], "printed_marks": 1,
                "source_block_index": 3, "computed_shorthand_marks": 0}
    exception = {"category": TEACHER_DECISION, "affected_id": "8.2",
                 "suggestions": [{"source_block_index": 3, "clarification": {"reason": "Confirm the last tick."}}]}
    correction = {
        "id": "owner-decision", "confirmation_status": "confirmed", "confirmed_at": "2026-11-30T00:00:00Z",
        "proposed_patch": {"category": TEACHER_DECISION, "operation": "replace_item_content", "affected_id": "8.2",
                           "target_id": "8.2", "source_block_index": 3, "solution_lines": ["x=5"],
                           "mark_points": [{"count": 1, "code": "A", "descriptor": "Calculated value",
                                            "source": "A", "semantic": "accuracy"}],
                           "reinterpretation_method": "structured_content_editor"},
    }
    structure = {"questions": [question], "exceptions": [exception], "summary": {}}
    for _ in range(2):
        patched, applied, issues = apply_confirmed_corrections(structure, {}, [correction])
        assert not issues and len(applied) == 1 and not patched["exceptions"]
        resolved, pending = build_semantic_plan(patched)
        assert not pending and resolved[0]["semantic_type"] == "accuracy"
    without_clarification, _, _ = apply_confirmed_corrections({**structure, "exceptions": []}, {}, [correction])
    assert len(build_semantic_plan(without_clarification)[1]) == 1


def test_confirmed_inline_math_remains_editable_without_promoting_prose():
    working = [r"y\neq\pm3", r"72\div8", "The first quantity is larger."]
    segments = [{"text": line, "content_role": "solution_working", "teacher_correction_id": "confirmed"}
                for line in working]
    issues = []
    blocks = _blocks_from_segments("8.2", "A", segments, issues)
    assert not issues
    assert [block["type"] for block in blocks] == ["math", "math", "prose"]
    assert [block["math"]["canonical_latex"] for block in blocks[:2]] == working[:2]
