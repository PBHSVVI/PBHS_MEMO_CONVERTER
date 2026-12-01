from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

import fitz
import pytest

from engine.src.memo_engine.marking_interpretation import question_source
from engine.src.memo_engine.metadata import extract_assessment_month, resolve_document_metadata
from engine.src.memo_engine.normalization import normalize_pdf
from engine.src.memo_engine.pdf_layout import build_pdf_document_map, ocr_layout_words
from engine.src.memo_engine.structure import derive_source_locator, extract_structure
from engine.src.memo_engine.visual_coordinates import openai_crop_pixels
from engine.src.memo_engine.visual_evidence import (
    _render_regions,
    bind_scanned_pdf_evidence,
    spatial_visual_groups,
    validate_visual_response,
)


def words(*lines):
    return [{"text": token, "bbox": [x + 26 * index, y, x + 26 * index + 22, y + 8]}
            for y, x, line in lines for index, token in enumerate(line.split())]


def normalize_layout(sheets, *, digital_pages=(), scanned=True):
    pages = [{
        "page": i, "width_points": 600, "height_points": 800,
        "visual_inspection_required": True, "ocr_required": scanned and i not in digital_pages,
        "effective_text": "\n".join(text for _, _, text in lines),
    } for i, lines in enumerate(sheets, 1)]
    layout = build_pdf_document_map(pages, [(words(*lines), []) for lines in sheets])
    return {"job_id": "synthetic", "content": {"kind": "pdf", "pages": pages, "document_map": layout}}


def test_separated_allocation_can_be_inside_the_page_margin():
    normalized = normalize_layout([[
        (30, 35, "QUESTION 1"),
        (80, 45, "1.1 Expand the expression"), (80, 375, "(2)"),
        (130, 45, "1.2 Evaluate f at (3)"),
        (180, 45, "1.3 Read the value (1) then explain"),
        (230, 45, "1.4 Calculate the result"), (230, 525, "(2)"),
        (290, 530, "[4]"), (340, 390, "TOTAL: 4 MARKS"),
    ]])
    structure = extract_structure(normalized)
    scored = {q["question_id"]: q["printed_marks"] for q in structure["questions"]}
    assert scored["1.1"] == scored["1.4"] == 2
    assert scored["1.2"] is None and scored["1.3"] is None
    assert structure["summary"]["observed_document_total"] == 4


def test_scan_hierarchy_totals_metadata_and_physical_evidence():
    sheets = [
        [(80, 35, "FORM IV MATHEMATICS PAPER 2 NOVEMBER 2026"), (110, 35, "TIME: 2 HOURS"),
         (125, 35, "TOTAL: 7 MARKS"), (185, 35, "INSTRUCTIONS:"), (200, 35, "1. Answer all questions"),
         (225, 35, "2. Show working"), (765, 250, "Page 1 of 4")],
        [(80, 35, "QUESTION 1 CONTINUED"), (140, 65, "1.1.2 Calculate the probability"),
         (140, 530, "(2)"), (220, 535, "[4]"), (260, 35, "QUESTION 2"),
         (290, 55, "2.1 What was the distance in 2078"), (290, 530, "(3)"),
         (640, 535, "[3]"), (690, 465, "TOTAL: [7]"), (765, 250, "Page 3 of 4")],
        [(90, 35, "QUESTION 1"), (125, 55, "1.1 Use the shared table below"),
         (230, 65, "1.1.1 Calculate the sum"), (230, 530, "(2)"),
         (305, 65, "1.2 = x + 1"), (320, 55, "2 = a + b"), (765, 250, "Page 2 of 4")],
        [(90, 240, "EXTRA SPACE"), (765, 250, "Page 4 of 4")],
    ]
    normalized = normalize_layout(sheets, digital_pages=(1, 3))
    structure = extract_structure(normalized)
    layout = normalized["content"]["document_map"]
    assert [p["logical_page"] for p in layout["pages"]] == [1, 3, 2, 4]
    assert [p["classification"] for p in layout["pages"]] == ["cover", "question", "question", "extra_space"]
    assert structure["exceptions"] == []
    assert [(s["resolved_major_question"], s["value"]) for s in structure["subtotals"]] == [("1", 4), ("2", 3)]
    assert structure["summary"]["observed_document_total"] == 7
    scored = [q for q in structure["questions"] if not q["context_only"]]
    assert [(q["question_id"], q["printed_marks"]) for q in scored] == [("1.1.1", 2), ("1.1.2", 2), ("2.1", 3)]
    continued = scored[1]
    assert continued["source_page"] == 2 and continued["source_logical_page"] == 3
    assert continued["source_heading_major"] == "1"
    assert continued["printed_marks_source"]["page"] == 2
    assert derive_source_locator(normalized, "1.1.2", continued["source_block_index"])["source_page"] == 2
    assert "Use the shared table" in question_source(scored[0], structure, normalized)
    assert "Use the shared table" in question_source(continued, structure, normalized)
    full_text = "\n".join(p["effective_text"] for p in normalized["content"]["pages"])
    metadata = resolve_document_metadata(full_text, None, filing_metadata={
        "schema_version": "1.0", "form": 4, "year": 2026,
        "paper": {"applicability": "required", "value": 2}, "assessment_type": "examination",
    })
    assert metadata["effective"]["grade_label"] == "FORM 4"
    assert metadata["effective"]["year"] == 2026
    assert metadata["effective"]["exam_type"] == "EXAMINATION"
    assert metadata["source_conflicts"] == {} and metadata["filing_conflicts"] == []
    assert extract_assessment_month(full_text, 2026) == "NOVEMBER"


def test_duplicate_headers_keep_distinct_source_crops_even_on_one_page():
    normalized = normalize_layout([[
        (50, 30, "QUESTION 1"), (80, 40, "1.1 Find the ratio"), (80, 520, "(2)"),
        (220, 30, "QUESTION 1"), (250, 40, "1.2 Find the distance"), (250, 520, "(3)"),
        (765, 250, "Page 1 of 1"),
    ]])
    structure = extract_structure(normalized)
    duplicate = next(e for e in structure["exceptions"] if e["category"] == "duplicate_question_identifier")
    occurrences = duplicate["suggestions"][0]["occurrences"]
    assert [o["source_page"] for o in occurrences] == [1, 1]
    assert len({o["source_region_asset"] for o in occurrences}) == 2
    assert occurrences[0]["source_region"][3] < occurrences[1]["source_region"][1]


@pytest.mark.parametrize(("second_item", "duplicate"), [("3.2", False), ("3.1", True)])
def test_unlabelled_repeated_heading_requires_a_continuing_item_sequence(second_item, duplicate):
    normalized = normalize_layout([
        [(50, 30, "QUESTION 3"), (90, 42, "3.1 Find the slope"), (90, 530, "(2)"),
         (765, 250, "Page 1 of 2")],
        [(50, 30, "QUESTION 3"), (90, 42, f"{second_item} Check the equation"), (90, 530, "(2)"),
         (765, 250, "Page 2 of 2")],
    ])
    structure = extract_structure(normalized)
    duplicated_heading = any(e["category"] == "duplicate_question_identifier" and e["affected_id"] == "3"
                             for e in structure["exceptions"])
    assert duplicated_heading == duplicate


def test_layout_merges_same_physical_marks_but_keeps_equal_independent_marks():
    primary = words((100, 40, "QUESTION 1"), (150, 42, "1.1 Explain the pattern"), (150, 530, "(2)"),
                    (240, 42, "1.2 Complete the pattern"), (240, 530, "(2)"), (310, 530, "[4]"))
    repeat = words((151, 532, "(2)"), (241, 531, "(2)"), (312, 531, "[4]"))
    pages = [{"page": 1, "width_points": 600, "height_points": 800, "effective_text": ""}]
    layout = build_pdf_document_map(pages, [(primary, repeat)])
    assert [b["allocation"]["value"] for b in layout["blocks"] if b.get("allocation")] == [2, 2]
    assert [b["value"] for b in layout["blocks"] if b["role"] == "subtotal"] == [4]


@pytest.mark.parametrize("reread", [None, "2.1.2", "2.4.2"])
def test_nested_label_recovery_requires_focused_ocr_agreement(reread):
    lines = words((100, 40, "QUESTION 2"), (150, 70, "2.1.1 First item"), (150, 530, "(2)"),
                  (240, 72, "2.4.2 Second item"), (240, 530, "(2)"))
    pages = [{"page": 1, "width_points": 600, "height_points": 800, "effective_text": ""}]
    layout = build_pdf_document_map(pages, [(lines, [])], reread_label=lambda block: reread)
    actual = [item for item in layout["blocks"] if item["role"] == "item"][-1]
    assert actual["question_id"] == (reread if reread == "2.1.2" else "2.4.2")
    assert actual.get("initial_ocr_question_id") == ("2.4.2" if reread == "2.1.2" else None)


def test_isolated_request_plan_uses_saved_figures_and_reserves_headroom():
    from engine.src.memo_engine.phase103_replay import _request_plan

    working = "answer_working"
    figures = [{"question_id": qid, "visual_evidence": [{"kind": "diagram_entry"}],
                "spatial_visual_groups": [{"reliable": True}]} for qid in ("3.3", "5.1.3", "7.1.1")]
    questions = figures + [{"question_id": str(qid), "visual_evidence": [{"kind": working}]} for qid in range(12, 44)]
    questions.append({"question_id": "7.1.2.3", "visual_evidence": []})
    capacity = {"available_trial_slots": 77, "supervised_worst_case_nusd": 1_706_409_600}
    plan = _request_plan(questions, capacity)
    assert plan["visual_questions"] == ["7.1.2.3"]
    assert plan["marking"] == plan["guideline_verify"] == 36
    assert plan["maximum_requests"] == 77
    assert plan["maximum_new_reservation_nusd"] == 1_155_000_000
    with pytest.raises(ValueError, match="ledger capacity"):
        _request_plan(questions, {**capacity, "available_trial_slots": 72})
    questions[-1]["question_id"] = "unexpected"
    with pytest.raises(ValueError, match="revised plan"):
        _request_plan(questions, capacity)


def test_tsv_pixel_geometry_is_mapped_to_source_page_points():
    line = "level\twidth\theight\tleft\ttop\ttext\n"
    record = line + "1\t1200\t1600\t0\t0\t\n5\t50\t20\t100\t220\t1.3\n"
    assert ocr_layout_words(record, [0, 0, 600, 800]) == [{"text": "1.3", "bbox": [50, 110, 75, 120]}]


def test_pdf_normalization_uses_ocr_layout_with_an_image_only_page(monkeypatch):
    from engine.src.memo_engine import normalization

    cover = [(60, 35, "FORM III MATHEMATICS PAPER 1 NOVEMBER 2026"),
             (90, 35, "INSTRUCTIONS:"), (110, 35, "1. Show all working"),
             (765, 250, "Page 1 of 2")]
    header = "level\twidth\theight\tleft\ttop\ttext\n"
    tsv = header + "1\t600\t800\t0\t0\t\n"
    for word in words(*cover):
        x, y, right, bottom = word["bbox"]
        tsv += f"5\t{right-x}\t{bottom-y}\t{x}\t{y}\t{word['text']}\n"
    monkeypatch.setattr(normalization, "_tesseract_version", lambda: "synthetic OCR")
    monkeypatch.setattr(normalization, "_ocr_image", lambda _, layout_mode=None:
                        tsv if layout_mode is not None else "\n".join(line[2] for line in cover))
    with fitz.open() as doc:
        image_document = _raster_source()
        with fitz.open(stream=image_document, filetype="pdf") as raster_doc:
            pix = raster_doc[0].get_pixmap()
            first = doc.new_page(width=600, height=800)
            first.insert_image(first.rect, stream=pix.tobytes("png"))
        second = doc.new_page(width=600, height=800)
        second.insert_text((40, 75), "QUESTION 1")
        second.insert_text((55, 120), "1.1 Calculate and explain your answer")
        second.insert_text((535, 120), "(2)")
        second.insert_text((535, 190), "[2]")
        second.insert_text((245, 765), "Page 2 of 2")
        source = doc.tobytes()
    content = normalize_pdf(source, {})
    assert [page["ocr_required"] for page in content["pages"]] == [True, False]
    assert content["document_map"]["pages"][0]["classification"] == "cover"
    structure = extract_structure({"job_id": "mixed", "content": content})
    assert [(q["question_id"], q["printed_marks"]) for q in structure["questions"]] == [("1", None), ("1.1", 2)]
    assert structure["summary"]["subtotal_sum"] == 2


def _raster_source(count=1):
    with fitz.open() as pdf:
        for page_number in range(count):
            page = pdf.new_page(width=600, height=800)
            page.insert_text((50, 60), f"Source page {page_number + 1}")
            page.draw_rect(fitz.Rect(140, 170, 400, 240))
            page.draw_line(fitz.Point(150, 205), fitz.Point(390, 205))
        return pdf.tobytes()


def test_region_budget_keeps_all_flagged_pages_and_uses_bounded_fallback(monkeypatch):
    count = 25
    sheets = [[(80, 30, f"QUESTION {n}"), (110, 40, f"{n}.1 First item"), (110, 540, "(1)"),
               (260, 40, f"{n}.2 Second item"), (260, 540, "(1)"), (765, 240, f"Page {n} of {count}")]
              for n in range(1, count + 1)]
    normalized = normalize_layout(sheets)
    monkeypatch.setenv("MEMO_VISION_MAX_REGIONS", "5")
    regions = _render_regions(_raster_source(count), normalized)
    assert {region["page"] for region in regions} == set(range(1, count + 1))
    assert all(region["page_fallback_for_region_budget"] for region in regions)
    assert all(not region["question_refs"] for region in regions)


@pytest.mark.parametrize("diagram", ["number line", "graph", "Venn diagram"])
def test_saved_full_page_localization_is_source_bound_and_keeps_figures(diagram):
    source = _raster_source()
    digest = hashlib.sha256(source).hexdigest()
    normalized = normalize_layout([[
        (70, 40, "QUESTION 3"), (100, 50, f"3.1 Draw the {diagram}"), (100, 530, "(2)"),
        (350, 50, "3.2 Show your working"), (350, 530, "(2)"), (765, 250, "Page 1 of 1"),
    ]])
    normalized["source"] = {"sha256": digest}
    with fitz.open(stream=source, filetype="pdf") as pdf:
        pixmap = pdf[0].get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
    raster_digest = hashlib.sha256(pixmap.tobytes("png")).hexdigest()
    name = "internal/visual/pages/page-0001.png"
    region = {"page": 1, "render_bbox": [0., 0., 600., 800.], "page_bbox": [0., 0., 600., 800.],
              "asset_path": name, "pixel_width": pixmap.width, "pixel_height": pixmap.height}
    observation = {"question_ref": None, "kind": "diagram_entry", "transcription": diagram,
                   "normalized_math": None, "confidence": .99, "source": "visual_overlay",
                   "bbox": [.21, .21, .67, .30]}
    crossed = {**observation, "question_ref": "3.2"}
    original = {"schema_version": "1.0", "page": 1, "visual_content_present": True,
                "evidence": [observation, crossed], "mark_changes": [], "warnings": []}
    converted = openai_crop_pixels(original, pixmap.width, pixmap.height)
    saved = validate_visual_response({**converted, "provider": "openai"}, region)
    visual = {"source_sha256": digest, "runs": [{"rendered_asset_ref": name, "success": True,
                                               "source_digest": digest, "crop_digest": raster_digest}],
              "coordinate_responses": [{"region_id": name, "crop_digest": raster_digest,
                                        "provenance": converted["coordinate_provenance"]}],
              "evidence": saved["evidence"], "mark_changes": [],
              "assets": [{"path": name, "page": 1, "sha256": raster_digest,
                          "render_bbox": region["render_bbox"], "page_bbox": region["page_bbox"]}]}
    rebound, artifacts = bind_scanned_pdf_evidence(source, normalized, visual)
    accepted, rejected = rebound["evidence"]
    assert accepted["owned_question_ref"] == "3.1" and accepted["recognition_asset_ref"] == name
    assert accepted["provider_bbox"] == observation["bbox"]
    assert rejected["effective"] is False
    assert visual["evidence"][0]["association_status"] == "unanchored"
    groups = spatial_visual_groups(rebound["evidence"], rebound["assets"])
    assert len(groups) == 1 and groups[0]["reliable"]
    assert groups[0]["rendered_asset_ref"] in {item["path"] for item in artifacts}
    replayed, repeated_assets = bind_scanned_pdf_evidence(source, normalized, rebound)
    assert replayed["evidence"] == rebound["evidence"] and repeated_assets == []


def test_review_offers_both_exact_scanned_occurrences():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required for review UI regression")
    root = Path(__file__).resolve().parents[2]
    html = (root / "docs/phase7-5-review/index.html").read_text(encoding="utf-8")
    model = re.search(r"// BEGIN VISUAL EVIDENCE FOCUS MODEL\n(.*?)// BEGIN VISUAL MARK CHANGE REVIEW MODEL",
                      html, re.S)[1]
    subprocess.run([node, "-e", model + """
        function reviewQuestionId(item) { return item.affected_id; }
        const refs = [
          'internal/visual/regions/page-0001-source-a.png',
          'internal/visual/regions/page-0002-source-b.png',
        ];
        const ex = {affected_id: '3', suggestions: [{occurrences: [
          {source_page: 1, source_region_asset: refs[0]},
          {source_page: 2, source_region_asset: refs[1]},
        ]}]};
        const candidates = visualEvidenceCandidates(ex, {questions: []});
        if (JSON.stringify(candidates.map(c => c.asset)) !== JSON.stringify(refs)) process.exit(1);
    """], check=True)
