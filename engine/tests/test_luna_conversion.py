import hashlib
from copy import deepcopy
from types import SimpleNamespace

import pymupdf
import pytest

from engine.src.memo_engine.ai_router import ProviderError
from engine.src.memo_engine.canonical import _blocks_from_segments, _content_segments
from engine.src.memo_engine.corrections import apply_confirmed_corrections
from engine.src.memo_engine.luna_conversion import (
    CONVERTER_ISSUE, TEACHER_DECISION, SourceGuidelineConverter, _admission_packet, _exception, _expanded_source,
    _figure_decision, _figure_expected, _group_questions, _recovery_batches, _schemas, _verification_input,
)
from engine.src.memo_engine.semantic import build_semantic_plan
from engine.src.memo_engine.simple_guideline import CHECKS
from engine.src.memo_engine.openai_adapter import _completed_group_members


def test_source_groups_preserve_neighbouring_questions_and_split_only_large_families():
    source = [{"question_id": f"{major}.{item}"} for major, length in ((3, 4), (4, 4), (19, 14))
              for item in range(1, length + 1)]
    groups = _group_questions(source)
    assert [len(group) for group in groups] == [4, 4, 5, 5, 4]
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
    assert _figure_expected({"source_line": "Represent the information on a Venn diagram."})
    assert _figure_expected({"context_only": True, "source_line": "The graphs shown below are used in the following items."})
    assert not _figure_expected({"source_line": "Calculate the gradient of the graph."})


def test_complex_items_shrink_groups_and_recovery_covers_the_entire_document():
    questions = [{"question_id": f"8.{index}", "printed_marks": 2} for index in range(1, 10)]
    questions[2]["source_line"] = "Sketch the graph on the axes."
    assert [len(group) for group in _group_questions(questions)] == [3, 5, 1]
    requests = {f"9.{index}": {"figure": index % 4 == 0} for index in range(1, 20)}
    batches = list(_recovery_batches(requests))
    assert [qid for batch in batches for qid in batch] == list(requests)
    assert all(len(batch) <= (2 if any(requests[q]["figure"] for q in batch) else 3) for batch in batches)


def test_verification_only_gets_revised_items_and_relevant_shared_context():
    packets = {"2.1": {"image_number": 1}, "2.2": {"image_number": 2}, "3.1": {"image_number": 3}}
    contexts = [{"image_number": 4, "context_for": ["2"]}, {"image_number": 5, "context_for": ["3"]}]
    scoped, context, images = _verification_input(packets, contexts, {"2.2": {}}, "abcde")
    assert scoped == {"2.2": {"image_number": 1}}
    assert context == [{"image_number": 2, "context_for": ["2"]}]
    assert images == ["b", "d"]


def test_partial_group_parser_preserves_only_closed_schema_valid_members():
    schema = {"properties": dict.fromkeys(("a", "b", "c"), {"type": "integer"})}
    def read(text):
        return _completed_group_members([{"type": "message", "content": [{"type": "output_text", "text": text}]}], schema)
    assert read('{"a":1,"b":"invalid","c":') == {"a": 1}
    assert read('{"a":1,"a":2,') == {}
    assert read('{"a":12') == {}


def test_partial_primary_moderation_and_verification_keep_processing(monkeypatch):
    questions = [{"question_id": f"{family}.{index}", "printed_marks": 1,
                  "source_region_asset": f"{family}.{index}.png"}
                 for family in range(1, 5) for index in range(1, 3)]
    assets = {q["question_id"]: {"page": 1, "path": q["source_region_asset"], "mime_type": "image/png",
                                 "question_refs": [q["question_id"]]} for q in questions}
    def packet(q, *_args, **_options):
        qid = q["question_id"]
        sha = hashlib.sha256(assets[qid]["path"].encode()).hexdigest()
        return {"question": qid, "allocation": 1, "prior_family_context": [], "crop_sha256": sha,
                "recognition_hints": []}, {}, assets[qid]
    monkeypatch.setattr("engine.src.memo_engine.luna_conversion.source_packet", packet)
    monkeypatch.setattr("engine.src.memo_engine.luna_conversion._project_guideline", lambda question, *_: question)
    award = {"code": "A", "criterion": "Value", "condition": "", "source_note": "", "from_questions": []}
    draft = {"decision": "complete", "explanation": "", "source_notes": [], "routes": [
        {"heading": "Method", "lines": [{"text": "x=2", "latex": "x=2", "awards": [award]}]}]}
    changed = deepcopy(draft)
    changed["routes"][0]["lines"][0]["awards"][0]["criterion"] = "Calculated value"
    approved = {"decision": "approved", "explanation": "", **dict.fromkeys(CHECKS, True)}
    converter = SourceGuidelineConverter.__new__(SourceGuidelineConverter)
    converter.job_id, converter.trial, converter.examples = "isolated", SimpleNamespace(source_sha256="bound"), []
    called, recovery = [], []

    def request(*, stage, schema, **_kwargs):
        ids = list(schema["properties"])
        family = ids[0].split(".")[0]
        called.append((family, stage))
        if stage == "primary":
            result = dict.fromkeys(ids, {"guideline": draft, "figure_bounds": None})
        elif stage == "moderation":
            report = {**approved, "revision": None} if family != "3" else {**approved, "decision": "corrected", "revision": changed}
            result = dict.fromkeys(ids, {"review": report, "figure_verified": True, "corrected_figure_bounds": None})
        else:
            result = dict.fromkeys(ids, {"review": approved, "figure_verified": True})
        if (family, stage) in {("1", "primary"), ("2", "moderation"), ("3", "verification")}:
            err = ProviderError("OPENAI_INCOMPLETE", "Truncated")
            err.partial_source_results = {ids[0]: result[ids[0]]}
            raise err
        return result

    def pending(requests, *_args):
        recovery.extend(requests)
        return {}

    converter._ask, converter._recover = request, pending
    saved = {}
    _, records = converter.convert({"questions": questions, "exceptions": []}, {}, {"assets": list(assets.values())},
                                   load_crop=str.encode, load=saved.get, save=saved.__setitem__, source=b"", store_crop=None)
    assert [q for q, row in records.items() if row["admitted"]] == ["2.1", "3.1", "4.1", "4.2"]
    assert recovery == ["1.1", "1.2", "2.2", "3.2"]
    assert records["1.1"]["primary"] == draft and ("1", "moderation") not in called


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


def test_confirmed_mark_edit_targets_a_parsed_four_part_item_without_renumbering():
    target = "8.6.11.2"
    baseline = {"questions": [{"question_id": target, "path": [8, 6, 11, 2], "printed_marks": 1,
                               "source_block_index": 15, "computed_shorthand_marks": 1}],
                "exceptions": [], "summary": {}}
    patch = {"category": "teacher_initiated_item_edit", "operation": "replace_item_content",
             "affected_id": target, "target_id": target, "replacement_id": target, "source_block_index": 15,
             "solution_lines": [], "printed_marks": 1, "expected_total": 1,
             "mark_points": [{"count": 1, "code": "CA", "semantic": "consistent_accuracy",
                              "descriptor": "CA from 8.6.11.1", "source": "1CA"}],
             "reconciliation_scope": "teacher_initiated_item",
             "reinterpretation_method": "structured_child_repair_editor"}

    def replay(overrides):
        correction = {"id": "confirmed-code", "confirmation_status": "confirmed", "proposed_patch": {**patch, **overrides}}
        return apply_confirmed_corrections(baseline, {}, [correction])

    corrected, applied, issues = replay({})
    assert len(applied) == 1 and not issues
    item, = corrected["questions"]
    assert item["question_id"] == target and item["printed_marks"] == 1 and item["mark_points"][0]["code"] == "CA"
    assert corrected["correction_overlay"]["history"][0]["domain"] == "item_content"
    for overrides in ({"source_block_index": 16}, {"replacement_id": "8.6.11.3"}):
        _, applied, issues = replay(overrides)
        assert not applied and issues


def test_confirmed_inline_math_remains_editable_without_promoting_prose():
    working = [r"y\neq\pm3", r"72\div8", "The first quantity is larger."]
    segments = [{"text": line, "content_role": "solution_working", "teacher_correction_id": "confirmed"}
                for line in working]
    issues = []
    blocks = _blocks_from_segments("8.2", "A", segments, issues)
    assert not issues
    assert [block["type"] for block in blocks] == ["math", "math", "prose"]
    assert [block["math"]["canonical_latex"] for block in blocks[:2]] == working[:2]


def test_source_diagram_correction_requires_owned_bounds_and_preserves_working():
    path = "internal/visual/regions/question.png"
    asset = {"path": path, "page": 1, "question_refs": ["8.2"], "preservation_method": "source_crop",
             "sha256": "a" * 64, "size_bytes": 5000, "pixel_width": 400, "pixel_height": 260,
             "page_bbox": [0, 0, 200, 300], "render_bbox": [0, 50, 200, 180], "owned_bbox": [0, 65, 200, 165]}
    question = {"question_id": "8.2", "source_page": 1, "source_block_index": 3, "printed_marks": 1,
                "source_review_assets": [asset], "computed_shorthand_marks": 0}
    exception = {"category": CONVERTER_ISSUE, "affected_id": "8.2", "suggestions": [
        {"source_block_index": 3, "clarification": {"reason": "Select the complete source figure."}}]}
    patch = {"category": CONVERTER_ISSUE, "operation": "replace_item_content", "affected_id": "8.2",
             "target_id": "8.2", "source_block_index": 3, "solution_lines": ["y=5"],
             "mark_points": [{"count": 1, "code": "A", "descriptor": "Graph", "source": "A", "semantic": "accuracy"}],
             "reinterpretation_method": "structured_content_editor"}
    structure = {"questions": [question], "exceptions": [exception], "summary": {}}
    def apply(selection):
        correction = {"id": "figure", "confirmation_status": "confirmed",
                      "proposed_patch": {**patch, "figure_selection": selection}}
        return apply_confirmed_corrections(structure, {}, [correction])

    for invalid in (None, {"path": "another.png", "bounds": [100, 200, 900, 800]},
                    {"path": path, "bounds": [100, 0, 900, 1000]}):
        _, applied, issues = apply(invalid)
        assert not applied and issues[0]["category"] == "correction_evidence_unresolved"
    result, applied, issues = apply({"path": path, "bounds": [100, 200, 900, 800]})
    assert len(applied) == 1 and not issues and not result["exceptions"]
    working, figure = _content_segments(result["questions"][0], [])
    assert working["text"] == "y=5" and figure["figure"]["rendered_asset_ref"] == path
    assert not build_semantic_plan(result)[1]


def test_filing_recheck_refuses_to_infer_on_missing_saved_evidence():
    from engine.src.memo_engine.luna_trial import LunaTrialFailure

    converter = object.__new__(SourceGuidelineConverter)
    converter.saved_only = True
    with pytest.raises(LunaTrialFailure, match="no new inference") as exc:
        converter._cached_request("key", "primary", "prompt", {}, (), lambda _: None, None)
    assert exc.value.code == "STAFF_FILING_RECHECK_EVIDENCE_MISSING"
