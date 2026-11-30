from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree as ET

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Inches, Mm, Pt
from PIL import Image

from .diagram_presentation import render_binary_tree
from .math_notation import VISUAL_UNICODE_MATH, latex_commands
from .presentation import decimal_comma, display_fractions, present_memo

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"

RENDERER_VERSION = "phase9.2"
RENDER_PROFILE = "PBHS_GDE_INTERNAL_V1"

REQUIRED_GLYPHS = "∴≤≥≠±−×÷√∈∪∩∅∞∠⟂∥≅ℝ✓"
TEX_GLYPHS = {
    **{latex_commands(latex)[0]: glyph for glyph, latex in VISUAL_UNICODE_MATH.items()
       if glyph in REQUIRED_GLYPHS and glyph != "−"},
    "sqrt": "√", "emptyset": "∅", "angle": "∠", "parallel": "∥", "cong": "≅",
}


class RenderingError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message
        self.details = details or {}


def _iter_items(items: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    for item in items:
        yield item
        yield from _iter_items(item.get("children", []))


def _iter_blocks(canonical: dict[str, Any]) -> Iterable[dict[str, Any]]:
    for question in canonical.get("questions", []):
        for block in question.get("context_blocks", []):
            yield block
        for item in _iter_items(question.get("items", [])):
            for block in item.get("context_blocks", []):
                yield block
            for alternative in item.get("alternatives", []):
                for block in alternative.get("blocks", []):
                    yield block


def _set_cell_margins(cell, top=55, start=70, bottom=55, end=70) -> None:
    tc = cell._tc
    tcPr = tc.get_or_add_tcPr()
    tcMar = tcPr.first_child_found_in("w:tcMar")
    if tcMar is None:
        tcMar = OxmlElement("w:tcMar")
        tcPr.append(tcMar)
    for m, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = tcMar.find(qn(f"w:{m}"))
        if node is None:
            node = OxmlElement(f"w:{m}")
            tcMar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def _set_cell_width(cell, twips: int) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcW = tcPr.find(qn("w:tcW"))
    if tcW is None:
        tcW = OxmlElement("w:tcW")
        tcPr.append(tcW)
    tcW.set(qn("w:w"), str(twips))
    tcW.set(qn("w:type"), "dxa")


def _set_table_fixed(table, widths_twips: list[int]) -> None:
    table.autofit = False
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    tblPr = table._tbl.tblPr
    layout = tblPr.find(qn("w:tblLayout"))
    if layout is None:
        layout = OxmlElement("w:tblLayout")
        tblPr.append(layout)
    layout.set(qn("w:type"), "fixed")

    tblW = tblPr.find(qn("w:tblW"))
    if tblW is None:
        tblW = OxmlElement("w:tblW")
        tblPr.append(tblW)
    tblW.set(qn("w:w"), str(sum(widths_twips)))
    tblW.set(qn("w:type"), "dxa")

    grid = table._tbl.tblGrid
    for child in list(grid):
        grid.remove(child)
    for width in widths_twips:
        col = OxmlElement("w:gridCol")
        col.set(qn("w:w"), str(width))
        grid.append(col)

    for row in table.rows:
        for idx, cell in enumerate(row.cells):
            if idx < len(widths_twips):
                _set_cell_width(cell, widths_twips[idx])
                _set_cell_margins(cell)
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP


def _set_cell_borders(cell, size: int = 4) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    borders = tcPr.find(qn("w:tcBorders"))
    if borders is None:
        borders = OxmlElement("w:tcBorders")
        tcPr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        tag = qn(f"w:{edge}")
        el = borders.find(tag)
        if el is None:
            el = OxmlElement(f"w:{edge}")
            borders.append(el)
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), str(size))
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "000000")


def _set_row_cant_split(row) -> None:
    trPr = row._tr.get_or_add_trPr()
    node = trPr.find(qn("w:cantSplit"))
    if node is None:
        node = OxmlElement("w:cantSplit")
        trPr.append(node)


def _set_row_keep_next(row) -> None:
    for cell in row.cells:
        for paragraph in cell.paragraphs:
            pPr = paragraph._p.get_or_add_pPr()
            keep = pPr.find(qn("w:keepNext"))
            if keep is None:
                keep = OxmlElement("w:keepNext")
                pPr.append(keep)


def _set_font(run, name: str = "Times New Roman", size: float = 9, *, bold=False, italic=False) -> None:
    run.font.name = name
    run.font.size = Pt(size)
    run.bold = bold
    run.italic = italic
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.rFonts
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    for attr in ("ascii", "hAnsi", "eastAsia", "cs"):
        rFonts.set(qn(f"w:{attr}"), name)


def _format_paragraph(p, *, align=None, before=0, after=0, line=1.0, keep_next=False) -> None:
    if align is not None:
        p.alignment = align
    fmt = p.paragraph_format
    fmt.space_before = Pt(before)
    fmt.space_after = Pt(after)
    fmt.line_spacing = line
    if keep_next:
        pPr = p._p.get_or_add_pPr()
        keep = pPr.find(qn("w:keepNext"))
        if keep is None:
            keep = OxmlElement("w:keepNext")
            pPr.append(keep)


def _clear_cell(cell) -> None:
    cell.text = ""
    p = cell.paragraphs[0]
    _format_paragraph(p)


def _append_page_field(paragraph) -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = paragraph.add_run()
    _set_font(run, size=9)
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = " PAGE "
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run._r.extend([fld_begin, instr, fld_sep, fld_end])


def _source_anchor(block: dict[str, Any]) -> tuple[Any, ...] | None:
    refs = block.get("source_refs") or []
    if not refs:
        return None
    anchor = refs[0].get("docx_anchor") if isinstance(refs[0], dict) else None
    if not isinstance(anchor, dict):
        return None
    return (
        anchor.get("unit_index"), anchor.get("row_index"),
        anchor.get("cell_index"), anchor.get("paragraph_index"),
    )


def _group_blocks(blocks: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    result: list[list[dict[str, Any]]] = []
    for block in blocks:
        key = _source_anchor(block)
        if (
            result
            and key is not None
            and key == _source_anchor(result[-1][-1])
            and block.get("type") != "figure"
            and result[-1][-1].get("type") != "figure"
        ):
            result[-1].append(block)
        else:
            result.append([block])
    return result


def _prepare_latex(latex: str) -> str:
    """Keep mathematics native while forcing accidental prose inside OMML upright."""
    holders: list[str] = []

    def protect(match: re.Match[str]) -> str:
        command = match.group(0)
        # Pandoc maps \overline to a native top bar. Its \bar accent uses
        # U+203E, which LibreOffice can render as an acute-looking glyph.
        holders.append(r"\overline" if command == r"\bar" else command)
        return f"@@P{len(holders) - 1}@@"

    value = re.sub(r"\\text\{[^{}]*\}", protect, latex)
    value = decimal_comma(display_fractions(value))
    # The arithmetic checker already treats adjacent factorials as factors.
    value = re.sub(r"(?<=\d)!\s*(?=\d+!)", r"!\\times ", value)
    value = re.sub(r"\\[A-Za-z]+", protect, value)
    functions = {"sin", "cos", "tan", "log", "ln", "lim", "max", "min"}

    def word(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.lower() in functions or token.isupper():
            return token
        return r"\text{" + token + "}"

    value = re.sub(r"\b[A-Za-z]{3,}\b", word, value)
    for index, original in enumerate(holders):
        value = value.replace(f"@@P{index}@@", original)

    # Normalise Unicode operators for Pandoc's TeX reader. The canonical
    # source remains unchanged; this is only the DOCX-native math transport.
    value = (
        value.replace("−", "-")
        .replace("∪", r"\cup{}")
        .replace("∩", r"\cap{}")
        .replace("ℝ", r"\mathbb{R}")
        .replace("∥", r"\parallel{}")
        .replace("∠", r"\angle{}")
        .replace("≅", r"\cong{}")
    )

    # LibreOffice can display a red parse marker for half-open interval
    # delimiters emitted as literal mismatched brackets. TeX left/right pairs
    # preserve the exact interval semantics without that renderer artefact.
    interval = re.compile(r"([\(\[])([^;\n]+);([^\)\]\n]+)([\)\]])")
    def interval_repl(match: re.Match[str]) -> str:
        whole = match.group(0)
        if r"\left" in whole or r"\right" in whole:
            return whole
        return (
            r"\left" + match.group(1)
            + match.group(2) + ";" + match.group(3)
            + r"\right" + match.group(4)
        )
    value = interval.sub(interval_repl, value)
    return value


def _separate_math_lines(latex: str) -> list[str]:
    """Split packed working at top-level semicolons, keeping coordinates and notes intact."""
    parts = []
    start = depth = 0
    for index, character in enumerate(latex):
        if index and latex[index - 1] == "\\":
            continue
        if character in "([{":
            depth += 1
        elif character in ")]}":
            depth -= 1
            if depth < 0:
                return [latex]
        elif character == ";" and depth == 0:
            parts.append(latex[start:index].strip())
            start = index + 1
    parts.append(latex[start:].strip())
    return parts if depth == 0 and all(parts) else [latex]


def _math_display_parts(block: dict[str, Any]) -> list[tuple[str, str]]:
    math = block.get("math") or {}
    source = str(math.get("source_text") or "").strip()
    latex = str(math.get("canonical_latex") or "").strip()

    lines = _separate_math_lines(latex)
    if len(lines) > 1:
        parts = []
        for line in lines:
            if parts:
                parts.append(("text", "\n"))
            parts.extend(_math_display_parts({"math": {"source_text": line, "canonical_latex": line}}))
        return parts

    if re.match(r"^∴\s*[A-Za-z]{3,}\b", source) and latex.startswith("∴"):
        return [("text", source)]

    final_implication = latex.rpartition(r"\therefore")
    if final_implication[0] and r"\text{" in final_implication[2]:
        conclusion = re.sub(r"\\text\{([A-Za-z ,.]+)\}", r"\1", final_implication[2]).strip()
        if "=" in final_implication[0] and re.fullmatch(r"[A-Za-z ,.]+", conclusion) and len(conclusion.split()) >= 3:
            return [("math", _prepare_latex(final_implication[0].strip())), ("text", "\n∴ " + conclusion)]

    # Long English reasons embedded inside a Word equation do not wrap safely
    # in a narrow memo column. Split only the explanatory parenthetical; the
    # mathematical expression itself remains native OMML.
    m = re.match(r"^(.+?)\s+\(([^()]*(?:[A-Za-z]{3,})[^()]*)\)\s*$", source)
    if m and m.group(1).strip():
        explanation = m.group(2).strip()
        # The canonical expression may already omit the source note. Only
        # strip a LaTeX suffix if it is that same explanatory text.
        suffix = re.search(
            r"(?P<wrapper>\\text\{\s*)?(?:\\left\s*)?\((?P<note>[^()]*)\)(?(wrapper)\s*\})\s*$",
            latex,
        )
        prefix_latex = latex
        if suffix:
            note = re.sub(r"\\text\{([^{}]*)\}", r"\1", suffix.group("note"))
            note = re.sub(r"\\right\s*$", "", note)
            if " ".join(note.split()) == " ".join(explanation.split()):
                prefix_latex = latex[:suffix.start()].rstrip()
        if prefix_latex:
            return [("math", _prepare_latex(prefix_latex)), ("text", " (" + explanation + ")")]

    # Unit prose after a compact expression, e.g. n=3 years 2 months.
    m = re.match(
        r"^(.+?=\s*[0-9.,-]+)\s+((?:years?|months?|weeks?|days?|hours?|minutes?)\b.*)$",
        source,
        re.I,
    )
    if m:
        # The prefix is deliberately taken from the source because this narrow
        # unit pattern contains only a compact scalar expression before prose.
        prefix = m.group(1).strip()
        if prefix:
            return [("math", _prepare_latex(prefix)), ("text", " " + m.group(2))]

    prepared = _prepare_latex(latex)
    stripped = prepared.strip()
    if stripped == "=":
        return [("text", "=")]
    if stripped.startswith("="):
        rest = stripped[1:].strip()
        return [("text", "= ")] + ([("math", rest)] if rest else [])
    if stripped.endswith("="):
        rest = stripped[:-1].strip()
        return ([("math", rest)] if rest else []) + [("text", " =")]
    return [("math", prepared)]


def _all_math_variants(canonical: dict[str, Any]) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for block in _iter_blocks(canonical):
        if block.get("type") != "math":
            continue
        for kind, value in _math_display_parts(block):
            if kind == "math" and value and value not in seen:
                seen.add(value)
                values.append(value)
    return values


def _math_bank_markers(index: int, latex: str) -> tuple[str, str]:
    digest = hashlib.sha256(latex.encode("utf-8")).hexdigest()[:12].upper()
    token = f"{index:04d}{digest}"
    return f"PBHSMATHSTART{token}", f"PBHSMATHEND{token}"


def _math_bank_markdown(latex_values: list[str]) -> str:
    sections: list[str] = []
    for index, latex in enumerate(latex_values):
        start, end = _math_bank_markers(index, latex)
        sections.extend([start, f"$${latex}$$", end])
    return "\n\n".join(sections) + "\n"


def _element_text(element: ET.Element) -> str:
    return "".join(node.text or "" for node in element.iter(f"{{{W_NS}}}t"))


def _math_mapping_error(
    latex_values: list[str],
    *,
    omath_count: int,
    omath_para_count: int,
    container_count: int,
    failing_index: int | None,
) -> RenderingError:
    details: dict[str, Any] = {
        "expected_expression_count": len(latex_values),
        "omml_container_count": container_count,
        "omath_count": omath_count,
        "omath_para_count": omath_para_count,
        "failing_expression_index": failing_index,
    }
    if failing_index is not None and 0 <= failing_index < len(latex_values):
        details["failing_expression_digest"] = hashlib.sha256(
            latex_values[failing_index].encode("utf-8")
        ).hexdigest()[:16]
    return RenderingError(
        "RENDER_MATH_MAPPING_FAILED",
        "Native equation conversion could not map every canonical expression unambiguously.",
        details=details,
    )


def _extract_pandoc_math_bank(
    root: ET.Element,
    latex_values: list[str],
) -> dict[str, tuple[ET.Element, ...]]:
    body = root.find(f".//{{{W_NS}}}body")
    all_equations = root.findall(f".//{{{M_NS}}}oMath")
    all_paragraphs = root.findall(f".//{{{M_NS}}}oMathPara")
    if body is None:
        raise _math_mapping_error(
            latex_values,
            omath_count=len(all_equations),
            omath_para_count=len(all_paragraphs),
            container_count=0,
            failing_index=0 if latex_values else None,
        )

    starts: dict[str, int] = {}
    ends: dict[str, int] = {}
    for index, latex in enumerate(latex_values):
        start, end = _math_bank_markers(index, latex)
        starts[start] = index
        ends[end] = index

    groups: dict[int, list[ET.Element]] = {}
    active_index: int | None = None
    ambiguous_index: int | None = None
    equations_outside_container = 0

    for child in body:
        text = _element_text(child).strip()
        if text in starts:
            next_index = starts[text]
            if active_index is not None or next_index in groups:
                ambiguous_index = next_index
                break
            active_index = next_index
            groups[next_index] = []
            continue
        if text in ends:
            closing_index = ends[text]
            if active_index != closing_index:
                ambiguous_index = closing_index
                break
            active_index = None
            continue

        equations = child.findall(f".//{{{M_NS}}}oMath")
        if not equations:
            continue
        if active_index is None:
            equations_outside_container += len(equations)
            continue
        groups[active_index].extend(equations)

    failing_index = ambiguous_index
    if failing_index is None and active_index is not None:
        failing_index = active_index
    if failing_index is None:
        failing_index = next(
            (
                index
                for index in range(len(latex_values))
                if index not in groups or not groups[index]
            ),
            None,
        )

    if (
        failing_index is not None
        or equations_outside_container
        or len(groups) != len(latex_values)
    ):
        raise _math_mapping_error(
            latex_values,
            omath_count=len(all_equations),
            omath_para_count=len(all_paragraphs),
            container_count=len(groups),
            failing_index=failing_index,
        )

    return {
        latex: tuple(groups[index])
        for index, latex in enumerate(latex_values)
    }


def _pandoc_math_bank(canonical: dict[str, Any]) -> dict[str, tuple[ET.Element, ...]]:
    latex_values = _all_math_variants(canonical)
    if not latex_values:
        return {}
    pandoc = shutil.which("pandoc")
    if not pandoc:
        raise RenderingError(
            "RENDER_PANDOC_MISSING",
            "Pandoc is required to create native Word mathematics on the hosted renderer.",
        )

    with tempfile.TemporaryDirectory(prefix="pbhs-math-") as td:
        td_path = Path(td)
        md_path = td_path / "math.md"
        docx_path = td_path / "math.docx"
        md_path.write_text(_math_bank_markdown(latex_values), encoding="utf-8")
        result = subprocess.run(
            [pandoc, str(md_path), "-o", str(docx_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=120,
        )
        if result.returncode != 0:
            raise RenderingError(
                "RENDER_MATH_CONVERSION_FAILED",
                "Pandoc could not convert canonical mathematics to native Word equations.",
            )
        with zipfile.ZipFile(docx_path) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
        return _extract_pandoc_math_bank(root, latex_values)


def _append_omml(
    paragraph,
    latex: str,
    bank: dict[str, tuple[ET.Element, ...]],
) -> None:
    equations = bank.get(latex)
    if not equations:
        raise RenderingError(
            "RENDER_MATH_LOOKUP_MISSING",
            "A canonical equation was missing from the native Word math bank.",
        )
    for equation in equations:
        element = parse_xml(ET.tostring(equation, encoding="unicode"))
        # The approved PBHS gold files use body text at 9 pt with mathematical
        # expressions visually one step larger. Explicit 10 pt math also avoids
        # Linux font-substitution compressing equations too aggressively.
        for rPr in element.iter(qn("w:rPr")):
            for tag in ("w:sz", "w:szCs"):
                node = rPr.find(qn(tag))
                if node is None:
                    node = OxmlElement(tag)
                    rPr.append(node)
                node.set(qn("w:val"), "20")
        paragraph._p.append(element)


def _add_text(paragraph, text: str, *, bold=False, italic=False, size=9) -> None:
    if not text:
        return
    run = paragraph.add_run(text)
    _set_font(run, size=size, bold=bold, italic=italic)


def _asset_bytes(
    source_bytes: bytes,
    canonical: dict[str, Any],
    supplemental_assets: dict[str, tuple[bytes, str]] | None = None,
) -> dict[str, tuple[bytes, str]]:
    assets = {item["asset_id"]: item for item in canonical.get("source", {}).get("assets", [])}
    result: dict[str, tuple[bytes, str]] = dict(supplemental_assets or {})
    if not assets:
        return result
    package_assets = {
        asset_id: meta for asset_id, meta in assets.items()
        if meta.get("package_path")
    }
    if package_assets:
        try:
            with zipfile.ZipFile(io.BytesIO(source_bytes)) as archive:
                for asset_id, meta in package_assets.items():
                    path = meta.get("package_path")
                    try:
                        result[asset_id] = (
                            archive.read(path),
                            str(meta.get("mime_type") or "application/octet-stream"),
                        )
                    except KeyError:
                        continue
        except zipfile.BadZipFile as exc:
            raise RenderingError("RENDER_SOURCE_PACKAGE_INVALID", "The source DOCX could not be reopened for figure rendering.") from exc
    for asset_id, (data, _) in result.items():
        meta = assets.get(asset_id) or {}
        expected_sha = str(meta.get("sha256") or "")
        expected_size = int(meta.get("size_bytes") or 0)
        if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
            raise RenderingError("RENDER_ASSET_DIGEST_MISMATCH", "A canonical figure asset failed its integrity check.")
        if expected_size and len(data) != expected_size:
            raise RenderingError("RENDER_ASSET_SIZE_MISMATCH", "A canonical figure asset failed its size check.")
    return result


def _figure_display_crop(image: Image.Image, figure: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """Trim margins around verified spatial evidence in the display copy."""
    if figure.get("preservation_method") != "source_crop" or not figure.get("visual_evidence_ids"):
        return None
    bounds, owned, evidence = (figure.get(key) for key in ("crop_bounds", "owned_bbox", "evidence_bbox_union"))
    if not all(
        isinstance(box, (list, tuple)) and len(box) == 4
        and all(isinstance(value, (int, float)) and math.isfinite(value) for value in box)
        and box[0] < box[2] and box[1] < box[3] for box in (bounds, owned, evidence)
    ):
        return None
    # Incomplete or conflicting ownership evidence cannot justify clipping.
    if not all(
        box[0] <= evidence[0] < evidence[2] <= box[2]
        and box[1] <= evidence[1] < evidence[3] <= box[3] for box in (bounds, owned)
    ):
        return None
    x0, y0, x1, y1 = bounds
    scale_x, scale_y = image.width / (x1 - x0), image.height / (y1 - y0)
    # The teacher chose the display frame. Padding could reintroduce the
    # surrounding source text or moderation marks they excluded.
    padding = 0 if figure.get("teacher_confirmed_crop") is True else 8
    left = max(x0, owned[0], evidence[0] - padding)
    top = max(y0, owned[1], evidence[1] - padding)
    right = min(x1, owned[2], evidence[2] + padding)
    bottom = min(y1, owned[3], evidence[3] + padding)
    return (math.floor((left - x0) * scale_x), math.floor((top - y0) * scale_y),
            min(image.width, math.ceil((right - x0) * scale_x)),
            min(image.height, math.ceil((bottom - y0) * scale_y)))


def _add_figure(paragraph, block: dict[str, Any], assets: dict[str, tuple[bytes, str]]) -> None:
    figure = block.get("figure") or {}
    asset_id = figure.get("asset_id")
    blob = assets.get(str(asset_id))
    if blob is None:
        raise RenderingError("RENDER_ASSET_MISSING", "A canonical figure asset could not be resolved during rendering.")
    data, mime = blob
    tree = figure.get("binary_probability_tree")
    if tree:
        data, mime = render_binary_tree(tree), "image/png"
    suffix = ".png"
    if "jpeg" in mime:
        suffix = ".jpg"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp:
        temp.write(data)
        temp_path = temp.name
    try:
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = paragraph.add_run()
        width_inches = 3.35
        height_inches: float | None = None
        crop = {}
        try:
            with Image.open(io.BytesIO(data)) as image:
                bounds = None if tree else _figure_display_crop(image, figure)
                width, height = image.size
                if bounds:
                    left, top, right, bottom = bounds
                    crop = {"l": left / width, "t": top / height,
                            "r": 1 - right / width, "b": 1 - bottom / height}
                    width, height = right - left, bottom - top
                natural_width = max(0.25, width / 150)
                natural_height = max(0.25, height / 150)
                scale = min(1.0, 4.2 / natural_width, 4.5 / natural_height)
                width_inches = natural_width * scale
                height_inches = natural_height * scale
        except Exception:
            pass
        if height_inches is None:
            run.add_picture(temp_path, width=Inches(width_inches))
        else:
            shape = run.add_picture(
                temp_path,
                width=Inches(width_inches),
                height=Inches(height_inches),
            )
            if crop:
                # Office clips the displayed frame but retains the exact
                # authenticated image inside the DOCX package.
                fill = shape._inline.graphic.graphicData.pic.blipFill
                rect = OxmlElement("a:srcRect")
                fill.insert_element_before(rect, "a:stretch", "a:tile")
                for edge, relative in crop.items():
                    rect.set(edge, str(round(relative * 100000)))
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass


def _render_block_group(cell, group: list[dict[str, Any]], bank, assets) -> None:
    if len(group) == 1 and group[0].get("type") == "figure":
        p = cell.add_paragraph() if cell.paragraphs[0].text or len(cell.paragraphs[0]._p) > 1 else cell.paragraphs[0]
        _format_paragraph(p, align=WD_ALIGN_PARAGRAPH.CENTER, after=1)
        _add_figure(p, group[0], assets)
        return

    p = cell.add_paragraph() if cell.paragraphs[0].text or len(cell.paragraphs[0]._p) > 1 else cell.paragraphs[0]
    _format_paragraph(p, after=0)
    contains_display_math = False
    previous_kind: str | None = None
    for block in group:
        kind = block.get("type")
        if previous_kind is not None and (kind == "prose" or previous_kind == "prose"):
            _add_text(p, " ")
        if kind == "prose":
            _add_text(p, str(block.get("text") or ""))
        elif kind == "math":
            parts = _math_display_parts(block)
            for part_index, (part_kind, value) in enumerate(parts):
                if part_index > 0 and part_kind == "text":
                    # _math_display_parts supplies its own leading space where needed.
                    pass
                if part_kind == "math":
                    _append_omml(p, value, bank)
                    contains_display_math = True
                else:
                    _add_text(p, value)
        elif kind == "note":
            _add_text(p, str(block.get("text") or ""))
        previous_kind = kind
    if contains_display_math and len(group) == 1 and group[0].get("type") == "math":
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER


def _descriptor(mark: dict[str, Any]) -> str:
    value = str(mark.get("descriptor") or "").strip()
    mark_type = str(mark.get("type") or "")
    provenance = mark.get("marking_provenance") or {}
    confirmed = bool((mark.get("correction_origin") or {}).get("correction_id")) or (
        provenance.get("origin") == "constructed_verified" and bool(provenance.get("verification_id"))
    )
    if confirmed:
        value = re.sub(r"(?i)^proposed\s*:\s*", "", value)
        value = re.sub(r"(?i)^correct (.+?) (?:answer|region entry)\s*[:,]\s*", r"\1 ", value)
        value = re.sub(r"(?i)^correct (answer|result)\s*[:,]\s*", r"\1 ", value)
        value = re.sub(r"(?i)^Identifies\s+", "Identify ", value)
        value = re.sub(r"(?i)^(?:states that|explains that)\s+", "", value)
        value = re.sub(
            r"(?i)\s*\((?:as shown in the teacher[’']s working|award for the correct (?:value|coefficient)"
            r"(?: of [a-z])?)\.?\)\s*(?=\(CA\b|$)",
            " ", value,
        ).strip()
        value = value[:1].upper() + value[1:]
    if mark_type == "consistent_accuracy":
        # Model values are examples of the evaluated step. Preserve any
        # explicit dependency, condition or acceptable variant in the criterion.
        numeric = re.fullmatch(r"(?i)(?:correct\s+)?(?:answer|result)\s*[:=]?\s+([\d.,]+%?)\.?(?:\s*\(CA\))?", value)
        if numeric:
            value = f"Correct follow-through (model result {numeric[1].rstrip('.')})"
        if re.search(r"(?i)\(CA\s+from\b", value):
            value = re.sub(r"(?i)\s*\(valid follow-through\)(?=\s*\(CA\s+from\b)", "", value)
            value = re.sub(r"(?i)\s*\(CA\)(?=\s*\(CA\s+from\b)", "", value)
            if confirmed:
                follow_through = re.fullmatch(
                    r"(.+?), using \d+ students out of \d+\. "
                    r"\(Allow the explicitly annotated CA for a valid result consequential on "
                    r"the student[’']s (.+?) in [Qq]?(\d+(?:\.\d+)+)\.\) \(CA from \3\)",
                    value, re.IGNORECASE,
                )
                if follow_through:
                    instruction, evidence, dependency = follow_through.groups()
                    value = f"{instruction} from the learner’s {evidence} (CA from {dependency})"
        elif "(CA)" not in value.upper():
            value = (value or "Answer") + " (CA)"
    return value or mark_type.replace("_", " ")


def _mark_signature(mark: dict[str, Any]) -> tuple[Any, ...]:
    ca = mark.get("consistent_accuracy") or {}
    return (
        str(mark.get("type") or ""),
        int(mark.get("count") or 0),
        str(mark.get("descriptor") or "").strip(),
        bool(ca.get("enabled")),
        tuple(str(x) for x in ca.get("dependency_item_ids", []) or []),
        tuple(str(x) for x in mark.get("acceptable_variants", []) or []),
    )


def _same_marking_scheme(alternatives: list[dict[str, Any]]) -> bool:
    if len(alternatives) < 2:
        return False
    signatures = [
        tuple(_mark_signature(mark) for mark in alt.get("marking_points", []))
        for alt in alternatives
    ]
    return bool(signatures[0]) and all(sig == signatures[0] for sig in signatures[1:])


def _render_marks(cell, alternatives: list[dict[str, Any]]) -> None:
    _clear_cell(cell)
    render_alternatives = alternatives[:1] if _same_marking_scheme(alternatives) else alternatives
    first = True
    for alt_index, alt in enumerate(render_alternatives):
        if alt_index > 0:
            p = cell.add_paragraph() if not first else cell.paragraphs[0]
            _format_paragraph(p, align=WD_ALIGN_PARAGRAPH.CENTER)
            _add_text(p, "OR", bold=True)
            first = False
        for mark in alt.get("marking_points", []):
            p = cell.paragraphs[0] if first else cell.add_paragraph()
            first = False
            _format_paragraph(p, after=1, line=1.05)
            indent = Inches(0.095 * min(int(mark.get("count") or 1), 3))
            p.paragraph_format.left_indent = indent
            p.paragraph_format.first_line_indent = -indent
            count = int(mark.get("count") or 0)
            tick = p.add_run("✓" * count)
            _set_font(tick, name="Segoe UI Symbol", size=9)
            descriptor = _descriptor(mark)
            _add_text(p, " " + descriptor)
            for variant in mark.get("acceptable_variants", []):
                if isinstance(variant, str) and variant.strip() and variant.strip() not in descriptor:
                    _add_text(p, "\nAccept also " + variant.strip())


def _render_working(
    cell,
    alternatives: list[dict[str, Any]],
    bank,
    assets,
    *,
    context_blocks: list[dict[str, Any]] | None = None,
) -> None:
    _clear_cell(cell)
    for group in _group_blocks(context_blocks or []):
        _render_block_group(cell, group, bank, assets)
    first_alt = True
    for alt_index, alt in enumerate(alternatives):
        if alt_index > 0:
            p = cell.add_paragraph()
            _format_paragraph(p, align=WD_ALIGN_PARAGRAPH.CENTER, before=1, after=1)
            _add_text(p, "OR", bold=True)
        groups = _group_blocks(alt.get("blocks", []))
        for group in groups:
            _render_block_group(cell, group, bank, assets)
        first_alt = False


def _render_context(cell, blocks: list[dict[str, Any]], bank, assets) -> None:
    _clear_cell(cell)
    for group in _group_blocks(blocks):
        _render_block_group(cell, group, bank, assets)


def _leaf_row_should_avoid_split(item: dict[str, Any]) -> bool:
    alternatives = item.get("alternatives", [])
    blocks = [block for alt in alternatives for block in alt.get("blocks", [])]
    block_count = len(blocks)
    char_count = 0
    figure_count = 0
    for block in blocks:
        if block.get("type") == "figure":
            figure_count += 1
        elif block.get("type") == "math":
            math = block.get("math") or {}
            char_count += len(str(math.get("plain_text") or math.get("source_text") or ""))
        else:
            char_count += len(str(block.get("text") or ""))

    # Prevent Word from splitting ordinary memo rows independently by cell,
    # which can strand the question number/marks on one page and the working
    # on the next. Very large future rows remain splittable by design.
    return block_count <= 24 and char_count <= 450 and figure_count <= 1


def _add_item_rows(table, item: dict[str, Any], bank, assets) -> None:
    children = item.get("children", [])
    context_blocks = item.get("context_blocks", [])
    alternatives = item.get("alternatives", [])

    if children and context_blocks:
        row = table.add_row()
        for cell in row.cells:
            _set_cell_borders(cell)
            _set_cell_margins(cell)
        _clear_cell(row.cells[0])
        _add_text(row.cells[0].paragraphs[0], str(item.get("number") or ""))
        _render_context(row.cells[1], context_blocks, bank, assets)
        _clear_cell(row.cells[2]); _clear_cell(row.cells[3])
        _set_row_keep_next(row)

    if not children:
        row = table.add_row()
        if _leaf_row_should_avoid_split(item):
            _set_row_cant_split(row)
        for cell in row.cells:
            _set_cell_borders(cell)
            _set_cell_margins(cell)
        _clear_cell(row.cells[0])
        _add_text(row.cells[0].paragraphs[0], str(item.get("number") or ""))
        _render_working(
            row.cells[1], alternatives, bank, assets,
            context_blocks=context_blocks,
        )
        _render_marks(row.cells[2], alternatives)
        _clear_cell(row.cells[3])
        p = row.cells[3].paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _add_text(p, f"({int((item.get('marks') or {}).get('computed') or 0)})")

    for child in children:
        _add_item_rows(table, child, bank, assets)


def _format_duration(duration_minutes: int) -> str:
    minutes = int(duration_minutes)
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} HOUR" if hours == 1 else f"{hours} HOURS"
    if minutes % 30 == 0:
        whole, half = divmod(minutes, 60)
        if half == 30:
            return f"{whole}½ HOURS" if whole else "½ HOUR"
    return f"{minutes} MINUTES"


def _cover(document: Document, canonical: dict[str, Any], page_count: int | None, *, review_draft: bool = False) -> None:
    meta = canonical.get("document_metadata", {})
    marks = canonical.get("totals", {}).get("computed")
    duration = meta.get("duration_minutes")
    subject_line = " ".join(
        str(value).strip()
        for value in (meta.get("subject"), meta.get("paper"))
        if value
    )

    assessment_date = " ".join(str(meta[field]) for field in ("assessment_month", "year") if meta.get(field))
    cover_lines = [
        ("PRETORIA BOYS HIGH SCHOOL", 12),
        ("MARKING GUIDELINES", 20),
        (subject_line or None, 14),
        (meta.get("grade_label"), 12),
        (meta.get("exam_type"), 12),
        (assessment_date, 11),
    ]
    for text, size in cover_lines:
        if not text:
            continue
        p = document.add_paragraph()
        _format_paragraph(p, align=WD_ALIGN_PARAGRAPH.CENTER, before=6, after=4)
        _add_text(p, str(text).upper(), bold=True, size=size)

    p = document.add_paragraph(); _format_paragraph(p, before=19, after=3)
    if review_draft:
        expected = canonical["totals"]["expected"]
        _add_text(p, "PRIVATE REVIEW DRAFT — INCOMPLETE", bold=True, size=10)
        p = document.add_paragraph(); _format_paragraph(p, after=3)
        _add_text(p, f"VERIFIED MARKS: {marks} OF {expected}", bold=True, size=10)
        p = document.add_paragraph(); _format_paragraph(p, after=3)
        pending = ", ".join(canonical["audit"]["private_review_draft"]["pending_questions"])
        _add_text(p, f"Working or marking criteria pending for: {pending}.", size=10)
    else:
        _add_text(p, f"MARKS: {marks}", bold=True, size=10)
    if duration is not None:
        p = document.add_paragraph(); _format_paragraph(p, after=1)
        _add_text(p, f"TIME: {_format_duration(int(duration))}", bold=True, size=10)
    p = document.add_paragraph(); _format_paragraph(p, after=0)
    extent = str(page_count) if page_count else "__PAGECOUNT__"
    _add_text(p, f"This marking guideline consists of {extent} pages including the cover page.", bold=True, size=10)


def _notes(document: Document) -> None:
    document.add_page_break()
    p = document.add_paragraph(); _format_paragraph(p, before=18, after=5, keep_next=True)
    _add_text(p, "MARKING NOTES", bold=True, size=10.5)
    notes = [
        "If a candidate answered a question TWICE, mark the FIRST attempt.",
        "If a candidate crossed out an answer and did not redo the question, mark the crossed-out answer.",
        "Consistent Accuracy (CA) applies to ALL aspects of the marking guideline. "
        "Award correct follow-through from the candidate's earlier result where applicable.",
        "It is UNACCEPTABLE to assume values or answers in order to complete a solution.",
        "(A) denotes an accuracy mark.",
    ]
    for idx, note in enumerate(notes, 1):
        p = document.add_paragraph()
        _format_paragraph(p, after=4)
        p.paragraph_format.left_indent = Inches(0.18)
        p.paragraph_format.first_line_indent = Inches(-0.18)
        _add_text(p, f"{idx}. {note}", size=10)


def _question_table(document: Document, question: dict[str, Any], bank, assets, *, last=False, total=None) -> None:
    table = document.add_table(rows=0, cols=4)
    widths = [892, 6552, 2232, 648]
    _set_table_fixed(table, widths)

    heading = table.add_row()
    heading._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    _set_row_cant_split(heading)
    _set_row_keep_next(heading)
    merged = heading.cells[0].merge(heading.cells[1]).merge(heading.cells[2]).merge(heading.cells[3])
    _set_cell_borders(merged)
    _clear_cell(merged)
    p = merged.paragraphs[0]
    _format_paragraph(p, keep_next=True)
    _add_text(p, str(question.get("heading") or f"QUESTION {question.get('number')}"), bold=True)

    header = table.add_row()
    header._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    _set_row_keep_next(header)
    for cell, title in zip(header.cells, ("Item", "Working", "Marking criteria", "Marks"), strict=True):
        _set_cell_borders(cell)
        shade = OxmlElement("w:shd")
        shade.set(qn("w:fill"), "EDEDED")
        cell._tc.get_or_add_tcPr().append(shade)
        p = cell.paragraphs[0]
        _format_paragraph(p, align=WD_ALIGN_PARAGRAPH.CENTER if title == "Marks" else None)
        _add_text(p, title, bold=True, size=8 if title == "Marks" else 9)

    question_context = question.get("context_blocks", [])
    if question_context:
        row = table.add_row()
        for cell in row.cells:
            _set_cell_borders(cell)
            _set_cell_margins(cell)
        _clear_cell(row.cells[0])
        _render_context(row.cells[1], question_context, bank, assets)
        _clear_cell(row.cells[2])
        _clear_cell(row.cells[3])

    for item in question.get("items", []):
        _add_item_rows(table, item, bank, assets)

    subtotal = table.add_row()
    _set_row_cant_split(subtotal)
    left = subtotal.cells[0].merge(subtotal.cells[1]).merge(subtotal.cells[2])
    for cell in (left, subtotal.cells[3]):
        _set_cell_borders(cell); _set_cell_margins(cell)
    _clear_cell(left); _clear_cell(subtotal.cells[3])
    p = left.paragraphs[0]; p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    _add_text(p, "Subtotal", bold=True)
    p = subtotal.cells[3].paragraphs[0]; p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    _add_text(p, f"[{int((question.get('subtotal') or {}).get('computed') or 0)}]", bold=True)

    if last:
        # Keep the final question subtotal with the TOTAL row so TOTAL cannot
        # become an otherwise-empty trailing page.
        _set_row_keep_next(subtotal)
        row = table.add_row()
        _set_row_cant_split(row)
        left = row.cells[0].merge(row.cells[1]).merge(row.cells[2])
        for cell in (left, row.cells[3]):
            _set_cell_borders(cell); _set_cell_margins(cell)
        _clear_cell(left); _clear_cell(row.cells[3])
        p = left.paragraphs[0]; p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _add_text(p, "TOTAL:", bold=True)
        p = row.cells[3].paragraphs[0]; p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        _add_text(p, str(int(total or 0)), bold=True)

    # Reapply fixed widths after row creation.
    _set_table_fixed(table, widths)


def _configure_section(document: Document, canonical: dict[str, Any]) -> None:
    section = document.sections[0]
    section.page_width = Mm(210)
    section.page_height = Mm(297)
    section.top_margin = Inches(0.55)
    section.bottom_margin = Inches(0.55)
    section.left_margin = Inches(0.55)
    section.right_margin = Inches(0.55)
    section.header_distance = Inches(0.25)
    section.footer_distance = Inches(0.25)
    section.different_first_page_header_footer = True

    meta = canonical.get("document_metadata", {})
    subject = str(meta.get("subject") or "").strip()
    paper = str(meta.get("paper") or "").replace("PAPER ", "P").strip()
    year = str(meta.get("year"))[-2:] if meta.get("year") is not None else ""
    header_text = " ".join(value for value in (subject, paper) if value)
    if year:
        header_text = f"{header_text}/{year}" if header_text else year

    header = section.header
    p = header.paragraphs[0]
    _format_paragraph(p, align=WD_ALIGN_PARAGRAPH.RIGHT)
    if header_text:
        _add_text(p, header_text, bold=True, size=9)

    footer = section.footer
    _append_page_field(footer.paragraphs[0])
    first_footer = section.first_page_footer
    _append_page_field(first_footer.paragraphs[0])


def _set_doc_defaults(document: Document) -> None:
    styles = document.styles
    normal = styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(9)
    normal._element.rPr.rFonts.set(qn("w:ascii"), "Times New Roman")
    normal._element.rPr.rFonts.set(qn("w:hAnsi"), "Times New Roman")


def render_docx(
    canonical: dict[str, Any],
    source_bytes: bytes,
    output_path: str | Path,
    *,
    page_count: int | None = None,
    supplemental_assets: dict[str, tuple[bytes, str]] | None = None,
    private_review_draft: bool = False,
) -> dict[str, Any]:
    draft = (private_review_draft and canonical.get("status") == "needs_review"
             and bool((canonical.get("audit", {}).get("private_review_draft") or {}).get("pending_questions")))
    if canonical.get("status") != "render_ready" and not draft:
        raise RenderingError("RENDER_INPUT_NOT_READY", "The canonical memo is not render-ready.")
    if canonical.get("render_profile") != RENDER_PROFILE:
        raise RenderingError("RENDER_PROFILE_UNSUPPORTED", "The selected renderer profile is not supported by Phase 6.")

    canonical = present_memo(canonical)
    bank = _pandoc_math_bank(canonical)
    assets = _asset_bytes(source_bytes, canonical, supplemental_assets)

    document = Document()
    _set_doc_defaults(document)
    _configure_section(document, canonical)
    _cover(document, canonical, page_count, review_draft=draft)
    _notes(document)
    document.add_page_break()

    questions = canonical.get("questions", [])
    total = canonical.get("totals", {}).get("computed")
    for index, question in enumerate(questions):
        _question_table(
            document,
            question,
            bank,
            assets,
            last=index == len(questions) - 1,
            total=total,
        )
        if index != len(questions) - 1:
            # A tiny zero-spacing paragraph separates native Word tables without
            # forcing a page break or visible blank line.
            p = document.add_paragraph()
            _format_paragraph(p, after=0, line=0.7)
            r = p.add_run("")
            _set_font(r, size=1)

    # Internal audit metadata; not printed.
    core = document.core_properties
    core.title = "PBHS Mathematics GDE Marking Guidelines"
    core.subject = f"Schema {canonical.get('schema_version')} / Renderer {RENDERER_VERSION} / {RENDER_PROFILE}"
    core.comments = f"document_id={canonical.get('document_id')}"

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    document.save(output)
    return preflight_docx(output, canonical)


def preflight_docx(path: str | Path, canonical: dict[str, Any]) -> dict[str, Any]:
    canonical = present_memo(canonical)
    path = Path(path)
    issues: list[str] = []
    try:
        with zipfile.ZipFile(path) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", errors="replace")
            settings = archive.read("word/settings.xml").decode("utf-8", errors="replace")
            rels_xml = archive.read("word/_rels/document.xml.rels")
            package_names = set(archive.namelist())
    except Exception as exc:
        raise RenderingError("RENDER_DOCX_INVALID", "The generated DOCX package could not be inspected.") from exc

    expected_math = sum(
        1
        for block in _iter_blocks(canonical)
        if block.get("type") == "math"
        for kind, _ in _math_display_parts(block)
        if kind == "math"
    )
    actual_math = xml.count("<m:oMath")
    if actual_math < expected_math:
        issues.append(f"MATH_COUNT:{actual_math}<{expected_math}")
    if "🗸" in xml:
        issues.append("LEGACY_TICK")
    if "�" in xml:
        issues.append("REPLACEMENT_CHARACTER")
    if "w:pgSz" not in xml or "w:pgMar" not in xml:
        issues.append("PAGE_SETTINGS_MISSING")
    if canonical.get("totals", {}).get("computed") is not None and "TOTAL:" not in xml:
        issues.append("TOTAL_ROW_MISSING")
    if "✓" not in xml:
        issues.append("CHECK_MARK_MISSING")

    expected_figures = sum(
        1 for block in _iter_blocks(canonical) if block.get("type") == "figure"
    )
    actual_figures = xml.count("<w:drawing")
    if actual_figures < expected_figures:
        issues.append(f"FIGURE_COUNT:{actual_figures}<{expected_figures}")
    relationship_root = ET.fromstring(rels_xml)
    image_targets = {
        str(node.get("Id")): str(node.get("Target") or "")
        for node in relationship_root
        if str(node.get("Type") or "").endswith("/image")
    }
    embedded_image_ids = re.findall(r'<a:blip[^>]+r:embed="([^"]+)"', xml)
    for relationship_id in embedded_image_ids:
        target = image_targets.get(relationship_id)
        if not target:
            issues.append("FIGURE_RELATIONSHIP_MISSING")
            continue
        package_path = posixpath.normpath(posixpath.join("word", target))
        if package_path not in package_names:
            issues.append("FIGURE_MEDIA_MISSING")

    return {
        "passed": not issues,
        "issues": issues,
        "expected_math_blocks": expected_math,
        "native_math_elements": actual_math,
        "expected_figure_blocks": expected_figures,
        "embedded_figure_elements": actual_figures,
        "renderer_version": RENDERER_VERSION,
        "render_profile": RENDER_PROFILE,
    }


def convert_docx_to_pdf(docx_path: str | Path, output_dir: str | Path) -> Path:
    libreoffice = shutil.which("libreoffice") or shutil.which("soffice")
    if not libreoffice:
        raise RenderingError("RENDER_OFFICE_ENGINE_MISSING", "LibreOffice is required for deterministic PDF export.")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="pbhs-lo-") as profile:
        env["HOME"] = profile
        if os.name == "nt":
            # The console launcher can wait on the existing desktop instance.
            libreoffice = str(Path(libreoffice).with_suffix(".exe"))
        result = subprocess.run(
            [
                libreoffice,
                "--headless",
                "--invisible",
                "--norestore",
                f"-env:UserInstallation={Path(profile).resolve().as_uri()}",
                "--convert-to", "pdf",
                "--outdir", str(output_dir),
                str(docx_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
            timeout=180,
        )
    pdf = output_dir / (Path(docx_path).stem + ".pdf")
    if result.returncode != 0 or not pdf.exists() or pdf.stat().st_size == 0:
        raise RenderingError("RENDER_PDF_EXPORT_FAILED", "The controlled office engine could not export the generated DOCX to PDF.")
    return pdf


def pdf_page_count(pdf_path: str | Path) -> int:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(pdf_path)).pages)
    except Exception as exc:
        raise RenderingError("RENDER_PDF_PAGECOUNT_FAILED", "The rendered PDF page count could not be determined.") from exc


def _memo_required_glyphs(canonical: dict[str, Any]) -> list[str]:
    visible: list[str] = []
    for block in _iter_blocks(present_memo(canonical)):
        if block.get("type") in {"prose", "note", "label"}:
            visible.append(str(block.get("text") or ""))
        elif block.get("type") == "math":
            # Only the display parts go into Word. The source transcription can
            # mention additional symbols while describing the answer.
            for kind, value in _math_display_parts(block):
                visible.append(value)
                if kind == "math":
                    math_expression = re.sub(r"\\text\{[^{}]*\}", "", value)
                    visible.extend(TEX_GLYPHS.get(command, "") for command in latex_commands(math_expression))
                    if "-" in math_expression:
                        visible.append("−")
                    if r"\mathbb{R}" in math_expression:
                        visible.append("ℝ")
    text = "\n".join(visible)
    glyphs = [glyph for glyph in REQUIRED_GLYPHS if glyph in text]
    # Every scored memo renders check marks even when the source did not contain them.
    if any(
        alt.get("marking_points")
        for question in canonical.get("questions", [])
        for item in _iter_items(question.get("items", []))
        for alt in item.get("alternatives", [])
    ) and "✓" not in glyphs:
        glyphs.append("✓")
    return glyphs


def preflight_pdf(pdf_path: str | Path, canonical: dict[str, Any]) -> dict[str, Any]:
    from pypdf import PdfReader

    path = Path(pdf_path)
    issues: list[str] = []

    try:
        reader = PdfReader(str(path))
        page_text = [(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:
        raise RenderingError(
            "RENDER_PDF_INVALID",
            "The generated PDF could not be inspected.",
        ) from exc

    pypdf_text = "\n".join(page_text)

    # Poppler gives us an independent Unicode extraction path. A required
    # codepoint is considered preserved when at least one of the two standard
    # extractors can recover it. This avoids treating an extractor-specific
    # mapping quirk as a visible glyph failure while retaining a real codepoint
    # check as required by the frozen rendering specification.
    poppler_text = ""
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        result = subprocess.run(
            [pdftotext, "-enc", "UTF-8", str(path), "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=30,
        )
        if result.returncode == 0:
            poppler_text = result.stdout.decode("utf-8", errors="replace")

    extraction_texts = [text for text in [pypdf_text, poppler_text] if text]
    primary_text = poppler_text or pypdf_text

    if not page_text:
        issues.append("PDF_NO_PAGES")
    if page_text and not page_text[-1].strip():
        issues.append("TRAILING_BLANK_PAGE")

    # A replacement character must be absent from every successful extraction.
    if any("�" in text for text in extraction_texts):
        issues.append("PDF_REPLACEMENT_CHARACTER")

    if "TOTAL:" not in primary_text:
        issues.append("PDF_TOTAL_MISSING")
    expected_total = canonical.get("totals", {}).get("computed")
    if expected_total is not None and str(int(expected_total)) not in primary_text:
        issues.append("PDF_TOTAL_VALUE_MISSING")

    required = _memo_required_glyphs(canonical)
    missing = [
        glyph
        for glyph in required
        if not any(glyph in text for text in extraction_texts)
    ]
    issues.extend(f"PDF_GLYPH_MISSING:{glyph}" for glyph in missing)

    fonts: list[dict[str, Any]] = []
    pdffonts = shutil.which("pdffonts")
    if pdffonts:
        result = subprocess.run(
            [pdffonts, str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=30,
            text=True,
        )
        if result.returncode == 0:
            lines = result.stdout.splitlines()[2:]
            for line in lines:
                parts = line.split()
                if len(parts) < 8:
                    continue

                # pdffonts always ends rows with:
                # encoding  emb  sub  uni  object-ID  generation.
                # Parse relative to the row end so variable-width / multi-word
                # font type labels cannot shift the embedding column.
                encoding = parts[-6]
                embedded = parts[-5].lower() == "yes"
                font_type = " ".join(parts[1:-6])
                fonts.append({
                    "name": parts[0],
                    "type": font_type,
                    "encoding": encoding,
                    "embedded": embedded,
                })

            if fonts and any(not item["embedded"] for item in fonts):
                issues.append("PDF_FONT_NOT_EMBEDDED")

    result = {
        "passed": not issues,
        "issues": issues,
        "page_count": len(page_text),
        "required_glyphs": required,
        "missing_glyphs": missing,
        "fonts": fonts,
        "text_extraction": {
            "pypdf_available": True,
            "pypdf_chars": len(pypdf_text),
            "pdftotext_available": bool(pdftotext),
            "pdftotext_chars": len(poppler_text),
            "total_found_pypdf": "TOTAL:" in pypdf_text,
            "total_found_pdftotext": "TOTAL:" in poppler_text if poppler_text else None,
        },
    }

    if issues:
        print(
            "Phase 6 PDF preflight failed: "
            + json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        )

    return result


def render_outputs(
    canonical: dict[str, Any],
    source_bytes: bytes,
    output_dir: str | Path,
    *,
    supplemental_assets: dict[str, tuple[bytes, str]] | None = None,
    private_review_draft: bool = False,
) -> dict[str, Any]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    docx_path = output_dir / "memo.docx"

    # First pass obtains actual pagination from the same office engine used for
    # the final PDF. Second pass writes the cover extent and exports again.
    draft_preflight = render_docx(
        canonical, source_bytes, docx_path, page_count=None,
        supplemental_assets=supplemental_assets, private_review_draft=private_review_draft,
    )
    if not draft_preflight["passed"]:
        raise RenderingError("RENDER_DOCX_PREFLIGHT_FAILED", "The generated DOCX failed structural preflight.")
    draft_pdf = convert_docx_to_pdf(docx_path, output_dir)
    pages = pdf_page_count(draft_pdf)

    final_preflight = render_docx(
        canonical, source_bytes, docx_path, page_count=pages,
        supplemental_assets=supplemental_assets, private_review_draft=private_review_draft,
    )
    if not final_preflight["passed"]:
        raise RenderingError("RENDER_DOCX_PREFLIGHT_FAILED", "The final DOCX failed structural preflight.")
    pdf_path = convert_docx_to_pdf(docx_path, output_dir)
    final_pages = pdf_page_count(pdf_path)
    if final_pages != pages:
        # One bounded correction pass if the extent text itself changed pagination.
        pages = final_pages
        final_preflight = render_docx(
            canonical, source_bytes, docx_path, page_count=pages,
            supplemental_assets=supplemental_assets, private_review_draft=private_review_draft,
        )
        pdf_path = convert_docx_to_pdf(docx_path, output_dir)
        final_pages = pdf_page_count(pdf_path)
    if final_pages != pages:
        raise RenderingError("RENDER_PAGECOUNT_UNSTABLE", "DOCX/PDF pagination did not stabilise after the extent update.")

    pdf_preflight = preflight_pdf(pdf_path, canonical)
    if not pdf_preflight["passed"]:
        issue_text = ", ".join(pdf_preflight.get("issues", [])[:8]) or "unknown"
        raise RenderingError(
            "RENDER_PDF_PREFLIGHT_FAILED",
            "The generated PDF failed deterministic preflight: " + issue_text,
            details=pdf_preflight,
        )

    return {
        "docx_path": str(docx_path),
        "pdf_path": str(pdf_path),
        "page_count": final_pages,
        "docx_preflight": final_preflight,
        "pdf_preflight": pdf_preflight,
    }
