from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
REVIEW_PAGE = ROOT / "docs" / "phase7-5-review" / "index.html"


def _section(name: str) -> str:
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    match = re.search(rf"// BEGIN {name}\s*(.*?)\s*// END {name}", html, flags=re.S)
    assert match, f"{name.lower()} is missing from the review page"
    return match.group(1)


def _evaluate(exceptions: list[dict], staged: list[dict] | None = None) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the review queue regression")
    program = (
        "const knownSpecs={};\n"
        + _section("REVIEW DEPENDENCY MODEL")
        + "\nconst input=JSON.parse(process.argv[1]),list=input.exceptions,staged=input.staged;"
        + "\nlet state=reconcileReviewQueue(list,{},staged);"
        + "\nconst first=state.selected_id;state=moveReviewQueue(state,1);const next=state.selected_id;"
        + "\nstate=moveReviewQueue(state,-1);const previous=state.selected_id;"
        + "\nstate=skipReviewQueue(state);"
        + "\nconsole.log(JSON.stringify({first,next,previous,skipped:state.selected_id,order:state.ids,actionable:actionableReviewQueue(list,staged).map(x=>x.id),targets:[...stagedTargetSet(staged)]}));"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", program, json.dumps({"exceptions": exceptions, "staged": staged or []})],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return json.loads(result.stdout)


def test_numbering_heading_groups_only_the_exact_shared_source_occurrence():
    def mismatch(id_, question, page, offset):
        return {"id": id_, "category": "question_parent_heading_mismatch", "affected_id": question,
                "suggestions": [{"source_question_id": question, "heading_question_id": "12",
                                 "source_page": page, "source_block_index": 3, "character_offset": offset}]}

    rows = [
        mismatch("parent", "7.1", 5, 10), mismatch("child", "7.1.1", 5, 20),
        mismatch("other_page", "7.2", 6, 30),
        {"id": "duplicate", "category": "duplicate_question_identifier", "affected_id": "7.1",
         "suggestions": [{"occurrences": [{"source_page": 2, "source_block_index": 1, "character_offset": 10},
                                        {"source_page": 5, "source_block_index": 3, "character_offset": 10}]}]},
        {"id": "heading_subtotal", "category": "question_total_mismatch", "affected_id": "12"},
    ]
    assert _evaluate(rows)["actionable"] == ["parent", "other_page"]


def test_mathematics_only_finding_groups_with_one_same_page_conflict():
    conflict = {"id": "deterministic", "category": "mathematical_consistency_conflict", "affected_id": "8.2",
                "suggestions": [{"source_refs": [{"page": 4}], "calculated_left": "7", "displayed_right": "8"}]}
    marking = {"id": "marking_review", "category": "marking_interpretation_review", "affected_id": "8.2",
               "suggestions": [{"source_page": 4, "guideline_math_conflict_only": True}]}
    independent = {**marking, "id": "independent", "suggestions": [{"source_page": 2, "guideline_math_conflict_only": True}]}
    assert _evaluate([conflict, marking, independent])["actionable"] == ["deterministic", "independent"]


def test_verified_working_waits_for_its_own_numbering_occurrence():
    numbering = {"id": "parent", "category": "question_parent_heading_mismatch", "affected_id": "7.2",
                 "suggestions": [{"source_question_id": "7.2", "heading_question_id": "12",
                                  "source_page": 5, "source_block_index": 3, "character_offset": 40}]}
    pending = {"id": "same_occurrence", "category": "marking_interpretation_review", "affected_id": "7.2",
               "suggestions": [{"source_page": 5, "source_block_index": 3, "depends_on_source_numbering": True}]}
    independent = {**pending, "id": "different_page",
                   "suggestions": [{"source_page": 4, "source_block_index": 3, "depends_on_source_numbering": True}]}
    assert _evaluate([numbering, pending, independent])["actionable"] == ["different_page", "parent"]


def test_saved_numbering_defers_only_the_verified_items_dependent_flags():
    staged = [{"id": "number", "proposed_patch": {"operation": "rename_question_identifier",
               "affected_id": "7.2", "target_id": "12.2", "source_block_index": 3,
               "source_locator": {"source_page": 5}}}]
    rows = [
        {"id": "draft", "category": "marking_interpretation_review", "affected_id": "7.2",
         "suggestions": [{"source_page": 5, "source_block_index": 3, "depends_on_source_numbering": True,
                          "rendered_asset_ref": "page-5"}]},
        {"id": "total", "category": "item_total_mismatch", "affected_id": "7.2"},
        {"id": "same_crop", "category": "visual_evidence_uncertain", "affected_id": "7.2",
         "suggestions": [{"page": 5, "rendered_asset_ref": "page-5"}]},
        {"id": "different_crop", "category": "visual_evidence_uncertain", "affected_id": "7.2",
         "suggestions": [{"page": 3, "rendered_asset_ref": "page-3"}]},
    ]
    assert _evaluate(rows, staged)["actionable"] == ["different_crop"]


def test_previous_next_and_skip_rotate_only_actionable_items():
    exceptions = [
        {"id": "parent", "category": "question_total_mismatch", "affected_id": "7"},
        {"id": "first", "category": "ambiguous_mark_semantics", "affected_id": "7.2"},
        {"id": "second", "category": "item_total_mismatch", "affected_id": "8.1"},
        {"id": "third", "category": "numbering_jump", "affected_id": "9.1"},
    ]
    result = _evaluate(exceptions)

    assert result["actionable"] == ["first", "second", "third"]
    assert result["first"] == "first"
    assert result["next"] == "second"
    assert result["previous"] == "first"
    assert result["skipped"] == "second"
    assert result["order"] == ["second", "third", "first"]


def test_confirmed_mark_updates_defer_related_totals_until_recheck():
    rows = [
        {"id": "item", "category": "item_total_mismatch", "affected_id": "3.1.2"},
        {"id": "parent", "category": "question_total_mismatch", "affected_id": "3",
         "review_subtotal": {"difference": 4}},
        {"id": "other", "category": "question_total_mismatch", "affected_id": "8"},
        {"id": "total", "category": "document_total_mismatch", "affected_id": None},
        {"id": "filing", "category": "document_metadata_source_conflict", "affected_id": None},
    ]
    change = {"id": "saved", "confirmation_status": "confirmed", "proposed_patch": {
        "operation": "replace_item_content", "target_id": "3.1.2", "expected_total": 4,
    }}
    assert _evaluate(rows, [change])["actionable"] == ["other", "filing"]
    assert _evaluate([rows[1], rows[3]], [change])["actionable"] == []
    # A new mismatch remains actionable once the correction has been applied.
    assert _evaluate([rows[1]], [{**change, "applied_at": "now"}])["actionable"] == ["parent"]
    # Working-only edits cannot defer a whole question's mark discrepancy.
    assert _evaluate([rows[1]], [{**change, "proposed_patch": {
        "operation": "replace_item_content", "target_id": "3.1.2", "solution_lines": ["x=1"],
    }}])["actionable"] == ["parent"]


def test_marking_draft_precedes_dependent_totals_without_hiding_math_conflicts():
    rows=[
        {"id":"total","category":"item_total_mismatch","affected_id":"1.1"},
        {"id":"draft","category":"marking_interpretation_review","affected_id":"1.1"},
        {"id":"math","category":"mathematical_consistency_conflict","affected_id":"1.1"},
        {"id":"other","category":"item_total_mismatch","affected_id":"1.2"},
    ]
    assert _evaluate(rows)["actionable"]==["math","draft","other"]
    assert "total" in _evaluate([row for row in rows if row["id"]!="draft"])["actionable"]


def test_skipped_item_remains_unresolved_and_returns_after_other_items():
    result = _evaluate([
        {"id": "one", "category": "item_total_mismatch", "affected_id": "1.1"},
        {"id": "two", "category": "item_total_mismatch", "affected_id": "2.1"},
    ])
    assert set(result["order"]) == {"one", "two"}
    assert result["order"][-1] == "one"


def test_page_preserves_drafts_and_blocks_navigation_while_correction_is_pending():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert "pbhs-review-draft:${jobId}:${exceptionId}" in html
    assert "saveDraft()" in html
    assert "restoreDraft(ex)" in html
    assert "Finish or cancel the saved correction before moving" in html
    assert "if(saved){" in html
    assert "if(saved&&saved.exception_id===body.exception_id)" not in html


def test_resume_reconciles_removed_confirmed_item_and_reports_advance():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert "reconcileReviewQueue(list,saved,staged,parentCompletionTargetSet(),currentProjection)" in html
    assert "advanced?'Saved'" in html
    assert "lastDecisionKey()" in html


def test_multiple_semantic_conflicts_have_question_progress_and_mark_position():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert "semanticConflictProgress(ex,currentActive,currentStaged)" in html
    assert "Semantic conflict ${index+1} of ${peers.length} for Question ${ex.affected_id}" in html
    assert "semanticCandidateIndex" in html

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for semantic queue presentation regression")
    model = _section("SEMANTIC QUEUE PRESENTATION MODEL")
    exceptions = [
        {"id": "one", "category": "ambiguous_mark_semantics", "affected_id": "7.2", "suggestions": [{"candidate_id": "7_2__m2"}]},
        {"id": "two", "category": "ambiguous_mark_semantics", "affected_id": "7.2", "suggestions": [{"candidate_id": "7_2__m6"}]},
        {"id": "three", "category": "ambiguous_mark_semantics", "affected_id": "7.2", "suggestions": [{"candidate_id": "7_2__m8"}]},
    ]
    program = (
        "const actionableReviewQueue=list=>list;\n" + model
        + "\nconst list=JSON.parse(process.argv[1]);console.log(JSON.stringify(semanticConflictProgress(list[1],list,[])));"
    )
    result = subprocess.run(
        [node, "--input-type=module", "-e", program, json.dumps(exceptions)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert json.loads(result.stdout) == {
        "index": 2,
        "total": 3,
        "label": "Semantic conflict 2 of 3 for Question 7.2",
    }

def test_repeated_exception_generations_have_one_logical_queue_row():
    result = _evaluate([
        {"id": "old", "category": "item_total_mismatch", "affected_id": "5.1", "message": "Question 5.1 printed 3 but computed 2."},
        {"id": "new", "category": "item_total_mismatch", "affected_id": "5.1", "message": "Question 5.1 printed 3 but computed 2."},
    ])
    assert result["order"] == ["new"]
    assert result["first"] == "new"


def test_save_next_is_the_only_normal_confirmation_path():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert "Save &amp; next" in html
    assert 'id="confirmApply"' not in html
    assert "Confirm, apply and recheck" not in html
    assert "invoke('confirm-correction',{correction_id:correction.id,defer_revalidation:true})" in html
    confirm_source = html.split("async function confirmCurrent()", 1)[1].split("async function applyStagedBatch", 1)[0]
    assert "resume-correction" not in confirm_source
    assert "monitorProcessing" not in confirm_source
    assert "Saved ✓" in confirm_source


def test_recheck_is_exposed_only_after_actionable_queue_is_empty():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert 'id="applyBatch" class="confirm hide">Recheck memo' in html
    assert "ready=staged.length>0&&remaining===0" in html
    assert "$('#applyBatch').classList.toggle('hide',!ready)" in html
    assert html.count("invoke('resume-correction'") == 1


def test_progress_uses_server_backed_staged_subtraction_and_remaining_workload():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert "effectiveStagedCorrections(effectiveConfirmedCorrections(confirmed))" in html
    assert "loadReviewState()" in html
    assert "remaining=actionableReviewQueue(currentActive,staged,parentCompletionTargetSet(),currentProjection).length" in html
    assert "Review ${position} of ${count}" in html
    assert "${staged.length} confirmed, awaiting recheck · ${applied} applied" in html
    assert "total=stagedDecisionCount+count" not in html


def test_bounded_item_editor_avoids_free_form_interpretation_route():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    assert "boundedItemEditorAllowed(currentException,target)" in html
    assert "child_repair:{target_id:target,replacement_id:replacement,printed_marks:restorationRequested?" in html
    assert "restore_source_state:restorationRequested" in html
    assert "supersedes_correction_id:supersedesCorrectionId" in html


def test_staged_target_removes_all_rows_and_progress_is_monotonic():
    active = [
        {"id": "parent", "category": "question_total_mismatch", "affected_id": "3"},
        {"id": "two-four-total", "category": "item_total_mismatch", "affected_id": "2.4"},
        {"id": "two-four-arithmetic", "category": "mark_arithmetic_mismatch", "affected_id": "2.4"},
        {"id": "geometry", "category": "geometry_line_relationship_conflict", "affected_id": "3.2"},
        {"id": "other", "category": "item_total_mismatch", "affected_id": "4.1"},
    ]
    after_24 = [{"id": "c24", "proposed_patch": {
        "operation": "replace_mark_points", "affected_id": "2.4"
    }}]
    after_32 = [*after_24, {"id": "c32", "patch": {
        "operation": "replace_item_content", "target_id": "3.2"
    }}]

    initial = _evaluate(active)
    first_save = _evaluate(active, after_24)
    second_save = _evaluate(active, after_32)
    reload = _evaluate(active, after_32)

    assert initial["actionable"] == [
        "two-four-total", "two-four-arithmetic", "geometry", "other"
    ]
    assert first_save["actionable"] == ["geometry", "other"]
    assert first_save["first"] == "geometry"
    assert second_save["actionable"] == ["parent", "other"]
    assert second_save["first"] == "parent"
    assert reload["actionable"] == second_save["actionable"]
    assert len(initial["actionable"]) > len(first_save["actionable"]) >= len(second_save["actionable"])
    assert first_save["targets"] == ["question:2.4"]


def test_structured_and_semantic_corrections_share_normalized_targets():
    active = [
        {"id": "content", "category": "geometry_line_relationship_conflict", "affected_id": "3.2"},
        {"id": "semantic-one", "category": "ambiguous_mark_semantics", "affected_id": "7.2",
         "suggestions": [{"candidate_id": "7_2__m1"}]},
        {"id": "semantic-two", "category": "ambiguous_mark_semantics", "affected_id": "7.2",
         "suggestions": [{"candidate_id": "7_2__m2"}]},
    ]
    staged = [
        {"proposed_patch": {"operation": "replace_item_content", "target_id": "3.2"}},
        {"proposed_patch": {"operation": "replace_mark_semantic", "candidate_id": "7_2__m1"}},
    ]
    result = _evaluate(active, staged)
    assert result["actionable"] == ["semantic-two"]
    assert result["targets"] == ["question:3.2", "semantic:7_2__m1"]

    grouped = _evaluate(
        [{"id": "group", "category": "question_allocation_pairing_ambiguous",
          "affected_id": "8.1,8.2"}],
        [{"proposed_patch": {"operation": "resolve_question_allocation_pairing",
          "allocations": [{"question_id": "8.1"}, {"question_id": "8.2"}]}}],
    )
    assert grouped["actionable"] == []
    assert grouped["targets"] == ["question:8.1", "question:8.2"]


def test_staged_child_keeps_parent_validation_actionable_until_explicit_done():
    active = [{"id": "parent", "category": "question_total_mismatch", "affected_id": "3"}]
    staged = [{"proposed_patch": {
        "operation": "replace_item_content", "target_id": "3.2"
    }}]
    assert _evaluate(active, staged)["actionable"] == ["parent"]
    assert _evaluate(active, [])["actionable"] == ["parent"]


def test_confirmation_requires_server_confirmed_row_then_reloads_server_state():
    html = REVIEW_PAGE.read_text(encoding="utf-8")
    confirm = html.split("async function confirmCurrent()", 1)[1].split(
        "async function applyStagedBatch", 1
    )[0]
    assert "r?.correction?.confirmation_status!=='confirmed'" in confirm
    assert "await loadReviewState()" in confirm
    assert "confirmedEffectiveStagingState(correction,currentStaged)" in confirm
    assert "Saved ✓ — not applied yet" in confirm
