"""Render a labelled qualification comparison using the GOLD equation renderer."""

from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Inches, Pt
from PIL import Image

from engine.src.memo_engine.renderer import (
    RenderingError, _append_omml, _append_page_field, _format_paragraph, _math_display_parts, _pandoc_math_bank,
    _set_doc_defaults, _set_table_fixed, convert_docx_to_pdf, pdf_page_count,
)
from engine.src.memo_engine.simple_guideline import display_latex


def _math(line):
    latex = display_latex(line["latex"])
    if latex:
        return {"type": "math", "math": {"canonical_latex": latex, "source_text": line["text"]}}
    return None


def _bank(blocks):
    return _pandoc_math_bank({"questions": [{"context_blocks": blocks}]})


def _write_guideline(document, draft, bank):
    if not draft:
        return
    if draft["explanation"]:
        document.add_paragraph(draft["explanation"])
    for route in draft["routes"]:
        if route["heading"]:
            document.add_heading(route["heading"], level=3)
        table = document.add_table(rows=1, cols=2)
        table.style = "Table Grid"
        _set_table_fixed(table, [5350, 4450])
        table.rows[0].cells[0].text = "Working"
        table.rows[0].cells[1].text = "Marking guideline"
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell in table.rows[0].cells:
            cell.paragraphs[0].paragraph_format.keep_with_next = True
        for line in route["lines"]:
            cells = table.add_row().cells
            paragraph = cells[0].paragraphs[0]
            block = _math(line)
            parts = _math_display_parts(block) if block else []
            if parts and all(kind != "math" or value in bank for kind, value in parts):
                for kind, value in parts:
                    if kind == "math":
                        _append_omml(paragraph, value, bank)
                    else:
                        paragraph.add_run(value)
            else:
                paragraph.add_run(line["text"])
                if line["latex"]:
                    paragraph.add_run(f"\n{line['latex']}")
            for index, award in enumerate(line["awards"]):
                p = cells[1].paragraphs[0] if not index else cells[1].add_paragraph()
                p.add_run(f"1{award['code']} ").bold = True
                p.add_run(award["criterion"])
                if award["condition"]:
                    p.add_run(f" ({award['condition']})")
    for note in draft["source_notes"]:
        document.add_paragraph(note)


def comparison(rows, crops, *, rechecked=False):
    drafts = [draft for row in rows.values() for draft in (
        row["primary"], (row["moderation"] or {}).get("revision"), row["guideline"],
    ) if draft]
    blocks = [block for draft in drafts for route in draft["routes"] for line in route["lines"] if (block := _math(line))]
    unrenderable = sum(bool(line["latex"]) and not _math(line) for draft in drafts
                       for route in draft["routes"] for line in route["lines"])
    try:
        bank = _bank(blocks)
    except RenderingError as error:
        if error.code != "RENDER_MATH_MAPPING_FAILED":
            raise
        bank = {}
        for block in blocks:
            try:
                bank.update(_bank([block]))
            except RenderingError as line_error:
                if line_error.code != "RENDER_MATH_MAPPING_FAILED":
                    raise
                unrenderable += 1
    document = Document()
    _set_doc_defaults(document)
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)
    section.left_margin = section.right_margin = Inches(0.68)
    section.top_margin = section.bottom_margin = Inches(0.64)
    document.styles["Normal"].font.size = Pt(10)
    document.styles["Normal"].paragraph_format.space_after = Pt(4)
    document.core_properties.title = "PBHS Mathematics | Phase 10.8 Qualification Draft"
    header = section.header.paragraphs[0]
    heading = "PBHS MATHEMATICS   |   PRIVATE QUALIFICATION DRAFT"
    header.add_run(heading + ("   |   SAVED-RESPONSE RECHECK" if rechecked else "")).bold = True
    _format_paragraph(header, after=4)
    _append_page_field(section.footer.paragraphs[0])
    for qid, row in rows.items():
        question_heading = document.add_heading(f"Question {qid}", level=1)
        question_heading.paragraph_format.page_break_before = True
        caption = document.add_paragraph(f"Original source crop · {row['printed_marks']} printed marks")
        caption.paragraph_format.keep_with_next = True
        if qid in crops:
            data = crops[qid]
            with Image.open(io.BytesIO(data)) as raster:
                w, h = raster.size
            document.add_picture(io.BytesIO(data), width=Inches(min(6.78, 2.9*w/h)))
        document.add_heading("Luna’s proposed memorandum", level=2)
        _write_guideline(document, row["primary"], bank)
        document.add_heading("Independent moderation", level=2)
        moderation = row["moderation"]
        if moderation:
            document.add_paragraph(moderation["explanation"])
            if moderation["revision"]:
                _write_guideline(document, moderation["revision"], bank)
        else:
            document.add_paragraph("Independent moderation unavailable for this item.")
        if row["verification"]:
            document.add_heading("Independent verification of the revision", level=3)
            document.add_paragraph(row["verification"]["explanation"])
        if row["guideline"]:
            result = document.add_paragraph()
            result.add_run("Final guideline. ").bold = True
            stage = "proposal" if moderation["decision"] == "approved" else "moderated revision"
            result.add_run(f"{row['printed_marks']} marks verified using the {stage} above.")
        else:
            document.add_heading("Final qualification finding", level=2)
            document.add_paragraph("No new marking guideline admitted.")
            labels = {
                "moderated_revision_waiting_for_independent_verification": (
                    "The moderator revised the working. The revised marking conditions still need independent verification."
                ),
                "source_transcription_discrepancy_in_notes": (
                    "The calculation and CA awards agree with the source. The note describing the handwritten value remains disputed."
                ),
            }
            for issue in row["issues"]:
                document.add_paragraph(labels.get(issue, issue.replace("_", " ").capitalize() + "."))
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp, "Phase-10.8-Qualification-Draft.docx")
        document.save(path)
        pdf = convert_docx_to_pdf(path, temp)
        with ZipFile(path) as docx:
            xml = docx.read("word/document.xml")
        native_math = xml.count(b"<m:oMath>")
        summary = {"pages": pdf_page_count(pdf), "native_equations": native_math,
                   "source_crops": len(crops), "math_lines_with_text_fallback": unrenderable}
        if blocks and not native_math:
            raise ValueError("The draft lost all of its editable mathematics")
        return {path.name: path.read_bytes(), pdf.name: pdf.read_bytes(),
                "render-summary.json": json.dumps(summary).encode()}, summary
