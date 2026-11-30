from __future__ import annotations

import copy
import hashlib
from types import SimpleNamespace

import pytest

from engine.src.memo_engine.canonical import build_canonical_memo
from engine.src.memo_engine.guideline_verification import (
    CHECKS, _eligible_scheme, require_complete_admission_cache, verify_guideline,
)
from engine.src.memo_engine.marking_interpretation import interpret_marking
from engine.src.memo_engine.semantic import build_semantic_plan, interpret_semantics
from engine.src.memo_engine.openai_credit import PBHS_URL, reconcile_ledger
from engine.src.memo_engine.visual_evidence import fuse_visual_evidence
from engine.tests.test_phase85b_marking import criterion, fixture, responder


CROP = b"immutable fixture crop"


def inputs(points=None):
    structure, normalized, visual = fixture()
    asset = visual["evidence"][0]["rendered_asset_ref"]
    visual["assets"] = [{"path": asset, "sha256": hashlib.sha256(CROP).hexdigest(), "mime_type": "image/png"}]
    fuse_visual_evidence(structure, visual)
    structure, _ = interpret_marking(
        structure, normalized, visual, interpreter=responder(points if points is not None else [
            {**criterion(code="M"), "descriptor": "correct method"}, criterion(code="A"),
        ]),
    )
    return structure, normalized, visual


def verify(packet, crop, mime):
    assert crop == CROP and mime == "image/png"
    return SimpleNamespace(value={
        "decision": "verified", "checks": {name: True for name in CHECKS},
        "selected_ids": [criterion["criterion_id"] for criterion in packet["criteria"] if criterion["category"] != "ambiguous"],
        "ambiguities_resolved": True, "reason": "", "readings": [], "criteria": [], "figure_bounds": [],
    })


def test_source_verified_constructed_marks_reach_the_normal_canonical_handoff():
    structure, normalized, visual = inputs()
    audit = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=verify)
    assert audit["summary"]["constructed_marking_points"] == 2
    assert not structure["exceptions"]
    semantic = interpret_semantics(structure)
    canonical, validation, _ = build_canonical_memo(
        {"id": normalized["job_id"], "source_filename": "fixture.pdf", "source_mime": "application/pdf"},
        {"source": {"sha256": "synthetic", "detected_kind": "pdf", "detected_mime": "application/pdf", "size_bytes": 1}},
        normalized, structure, semantic, b"%PDF-synthetic",
    )
    item = canonical["questions"][0]["items"][0]
    points = item["alternatives"][0]["marking_points"]
    assert len(points) == 2 and all(p["marking_provenance"]["origin"] == "constructed_verified" for p in points)
    assert all("source_marking" not in p and p["applies_to_block_ids"] for p in points)
    assert canonical["totals"]["computed"] == 2
    assert validation["mathematical_consistency"]["checked_expression_count"] == 1
    assert validation["handoff_ready"] and canonical["status"] == "render_ready"


def test_explicit_source_point_is_preserved_distinct_from_verified_construction():
    structure, normalized, visual = inputs([
        criterion("explicit", code="M", quote="1M method", allocation=["e1"]), criterion(code="A"),
    ])
    original = copy.deepcopy(structure["questions"][0]["mark_points"][0])
    verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=verify)
    assert structure["questions"][0]["mark_points"][0] == original
    assert structure["questions"][0]["mark_points"][1]["notation"] == "constructed_verified"


def test_converter_repair_has_a_second_source_check_and_preserves_raw_evidence():
    structure, normalized, visual = inputs()
    old = copy.deepcopy(visual)
    calls = []

    def independent(packet, crop, mime):
        result = verify(packet, crop, mime)
        calls.append(packet["observations"][0]["transcription"])
        if len(calls) == 1:
            result.value.update(decision="repairable", readings=[{
                "evidence_id": "e0", "transcription": "2 + 3 = 5", "normalized_math": "2+3=5",
            }])
        return result

    audit = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=independent)
    assert calls == ["2+3=5", "2 + 3 = 5"]
    assert audit["summary"]["repaired_readings"] == 1 and visual == old


@pytest.mark.parametrize("mode", ["source_issue", "missing_check", "unknown_id", "wrong_total", "bad_crop"])
def test_verification_never_releases_genuine_or_unsupported_marking(mode):
    structure, normalized, visual = inputs([criterion(count=3)] if mode == "wrong_total" else None)

    def independent(packet, crop, mime):
        result = verify(packet, crop, mime)
        if mode == "source_issue":
            result.value.update(decision="source_issue", reason="Written source equality conflicts.")
        if mode == "missing_check":
            result.value["checks"]["explicit_instructions"] = False
        if mode == "unknown_id":
            result.value["selected_ids"][0] = "unknown"
        return result

    if mode == "bad_crop":
        with pytest.raises(ValueError, match="crop digest"):
            verify_guideline(structure, normalized, visual, load_crop=lambda _: b"different", verifier=independent)
        return
    verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=independent)
    assert not structure["questions"][0]["mark_points"]
    assert len(structure["exceptions"]) == 1


def test_verified_draft_reuses_exact_audit_without_provider_io():
    structure, normalized, visual = inputs()
    second = copy.deepcopy(structure)
    cached = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=verify)
    reuse = verify_guideline(second, normalized, visual, load_crop=lambda _: pytest.fail("unnecessary source I/O"),
                             verifier=None, cached=cached)
    assert second == structure
    assert "verification_calls" not in reuse["summary"]


def test_cached_verified_alternatives_use_source_boundary_before_mark_admission():
    from engine.src.memo_engine.canonical import _content_segments, _split_alternative_segments

    structure, normalized, visual = inputs()
    q = structure["questions"][0]
    first = visual["evidence"][0]
    source_asset = first["rendered_asset_ref"]
    visual["evidence"].append({
        **first, "evidence_id": "second", "transcription": "OR 3+2=5",
        "normalized_math": "3+2=5",
    })
    q["visual_solution_segments"] = [{
        "text": "3+2=5", "raw_transcription": "OR 3+2=5",
        "interpretation_evidence_id": "second", "rendered_asset_ref": source_asset, "evidence_order": 2,
    }]
    q["marking_interpretation"]["unconfirmed"] = [
        {"category": "proposed", "criterion_id": "first-mark", "count": 2, "code": "M",
         "descriptor": "First permitted solution", "solution_evidence_ids": ["e0"], "alternative": 0},
        {"category": "proposed", "criterion_id": "second-mark", "count": 2, "code": "M",
         "descriptor": "Second permitted solution", "solution_evidence_ids": ["second"], "alternative": 1},
    ]
    before = copy.deepcopy(structure)
    saved = verify_guideline(before, normalized, visual, load_crop=lambda _: CROP, verifier=verify)
    immutable_saved = copy.deepcopy(saved)
    result = verify_guideline(structure, normalized, visual, cached=saved, verifier=None,
                              load_crop=lambda _: pytest.fail("exact verification cannot cause any reads"))
    assert saved == immutable_saved
    assert result["summary"]["verified_questions"] == 1
    assert len(q["mark_points"]) == 2
    assert q["computed_shorthand_marks"] == 2
    branches = _split_alternative_segments(_content_segments(q, []))
    assert [[s["interpretation_evidence_id"] for s in branch] for branch in branches] == [["e0"], ["second"]]


def test_duplicate_awards_still_fail_when_two_points_share_one_unsegmented_step():
    structure, normalized, visual = inputs([
        {**criterion(code="M"), "descriptor": "First award"},
        {**criterion(code="M"), "descriptor": "Second award with no distinct source link"},
    ])
    audit = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=verify)
    assert audit["summary"]["rejection_duplicate_award"] == 1
    assert not structure["questions"][0]["mark_points"]


def test_equivalent_answer_wording_does_not_create_an_unverified_award_branch():
    structure, normalized, visual = inputs()
    question = structure["questions"][0]
    visual["evidence"].append({
        **visual["evidence"][0], "evidence_id": "equivalent", "transcription": "OR 3+2=5",
        "normalized_math": "3+2=5",
    })
    audit = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=verify)
    assert audit["summary"]["verified_questions"] == 1
    assert question["computed_shorthand_marks"] == 2
    assert not any(segment.get("source_alternative_start") for segment in question["visual_solution_segments"])


def legacy_response(packet, crop, mime):
    result = verify(packet, crop, mime)
    result.value["selected_ids"] = packet["solution_ids"]
    result.value["criteria"] = [
        {key: p[key] for key in ("count", "code", "descriptor", "alternative", "solution_evidence_ids")}
        for p in packet["criteria"] if p["category"] != "ambiguous"
    ]
    return result


@pytest.mark.parametrize("failure", [None, "wrong_count", "foreign_link", "mixed_ids", "outside_crop"])
def test_saved_legacy_solution_ids_require_complete_matching_criteria(failure):
    points = [{**criterion(code="M"), "descriptor": "method"},
              {**criterion(code="A"), "descriptor": "calculation is correct"}]
    structure, normalized, visual = inputs(points)
    if failure == "outside_crop":
        q = structure["questions"][0]
        visual["evidence"].append({**visual["evidence"][0], "evidence_id": "other_step",
                                   "rendered_asset_ref": "internal/visual/compatible-but-not-checked.png"})
        q["marking_interpretation"]["unconfirmed"][1]["solution_evidence_ids"] = ["other_step"]

    def old_adapter(packet, crop, mime):
        result = legacy_response(packet, crop, mime)
        if failure == "wrong_count":
            result.value["criteria"][0]["count"] += 1
        elif failure == "foreign_link":
            result.value["criteria"][0]["solution_evidence_ids"] = ["foreign"]
        elif failure == "mixed_ids":
            result.value["selected_ids"] += [packet["criteria"][0]["criterion_id"]]
        return result

    untouched = copy.deepcopy(structure)
    saved = verify_guideline(untouched, normalized, visual, load_crop=lambda _: CROP, verifier=old_adapter)
    audit = verify_guideline(structure, normalized, visual, cached=saved, verifier=None,
                             load_crop=lambda _: pytest.fail("legacy replay must use the saved response"))
    require_complete_admission_cache(saved, audit)
    admission = next(iter(audit["items"].values()))["admission"]
    assert all(entry["resolves_as_solution_evidence"] for entry in admission["selected_ids"]
               if not entry["resolves_as_criterion"])
    if failure:
        expected = "solution_outside_verified_crop" if failure == "outside_crop" else "unresolved_criterion_ids"
        assert expected in admission["rejection_reasons"]
        assert not structure["questions"][0]["mark_points"]
    else:
        assert admission["selection_mode"] == "legacy_solution_ids"
        assert admission["scheme"]["branch_totals"] == {0: 2}
        assert len(structure["questions"][0]["mark_points"]) == 2
        assert not build_semantic_plan(structure)[1]


def test_replay_preserves_source_instruction_even_when_provider_claims_ambiguity_is_resolved():
    structure, normalized, visual = inputs([
        {**criterion(code="M"), "descriptor": "method"}, criterion(),
        criterion("ambiguous", count=None, code="", quote="CA", allocation=["e1"]),
    ])
    audit = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=legacy_response)
    admission = next(iter(audit["items"].values()))["admission"]
    assert admission["rejection_reasons"] == ["source_instruction_unresolved"]
    assert not structure["questions"][0]["mark_points"]
    assert structure["exceptions"][0]["suggestions"][0]["unconfirmed_criteria"][-1]["allocation_quote"] == "CA"


def test_unreliable_diagram_reading_keeps_verified_pixels_and_independent_mark():
    structure, normalized, visual = fixture()
    evidence = visual["evidence"][0]
    visual["evidence"].append({**evidence, "evidence_id": "diagram", "kind": "diagram_entry",
                               "confidence": .68, "source_page_bbox": [25, 145, 45, 160]})
    visual["assets"] = [{"path": evidence["rendered_asset_ref"], "sha256": hashlib.sha256(CROP).hexdigest(),
                         "mime_type": "image/png", "page": 1, "question_refs": ["1.1"],
                         "render_bbox": [0, 0, 240, 240], "owned_bbox": [5, 10, 210, 220],
                         "page_bbox": [0, 0, 500, 800], "pixel_width": 240, "pixel_height": 240,
                         "size_bytes": 1024, "preservation_method": "source_crop"}]
    fuse_visual_evidence(structure, visual)
    structure, _ = interpret_marking(structure, normalized, visual, interpreter=responder([
        {**criterion(code="M"), "descriptor": "method"}, criterion(steps=["diagram"]),
    ]))

    def verified_diagram(packet, crop, mime):
        result = legacy_response(packet, crop, mime)
        result.value["figure_bounds"] = [{"evidence_id": "diagram", "bounds": [.1, .5, .7, .85]}]
        return result

    audit = verify_guideline(structure, normalized, visual, load_crop=lambda _: CROP, verifier=verified_diagram)
    question = structure["questions"][0]
    assert question["spatial_visual_groups"][0]["reliable"]
    assert question["computed_shorthand_marks"] == 1
    assert audit["summary"]["partially_verified_questions"] == 1
    assert audit["summary"]["rejection_unavailable_spatial_evidence"] == 1
    assert any(row["category"] == "marking_interpretation_review" for row in structure["exceptions"])


def test_alternatives_use_the_printed_maximum_with_branch_local_step_links():
    question = {"printed_marks": 1, "visual_solution_segments": [
        {"text": "2+3=5", "interpretation_evidence_id": "e0"},
        {"text": "OR"}, {"text": "3+2=5", "interpretation_evidence_id": "e1"},
    ]}
    primary = criterion(steps=["e0"])
    alternative = {**criterion(steps=["e1"]), "alternative": 1}
    assert _eligible_scheme(question, [primary, alternative], {"e0", "e1"})
    assert not _eligible_scheme(question, [primary, {**alternative, "solution_evidence_ids": ["e0"]}], {"e0", "e1"})
    assert not _eligible_scheme(question, [primary, primary, alternative], {"e0", "e1"})


def test_credit_reconciliation_keeps_uncertain_requests_reserved():
    class Store:
        base = PBHS_URL
        objects = {
            "002-reservation.json": {"stage": "marking", "request_ceiling_nusd": 50000},
            "002-receipt.json": {"usage": {"estimated_cost_nusd": 20000}, "charged_budget_nusd": 22000},
            "003-reservation.json": {"stage": "guideline_verify", "request_ceiling_nusd": 60000},
        }

        def _request_json(self, method, path, **kwargs):
            assert method == "POST" and path == "/storage/v1/object/list/memo-files"
            return [{"name": name} for name in self.objects]

        def download_json(self, _bucket, path):
            return self.objects[path.rsplit("/", 1)[1]]

    report = reconcile_ledger(Store())
    assert report["reservations"] == 2 and report["uncertain_charges"] == 1
    assert report["priced_nusd"] == 20000 and report["accounted_upper_nusd"] == 82000
    assert report["available_worker_slots"] == 96
