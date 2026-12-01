from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from difflib import SequenceMatcher
from typing import Any
from xml.etree import ElementTree as ET

from .geometry_validation import geometry_consistency_issues
from .diagram_presentation import verified_binary_tree
from .math_notation import (
    SUPPORTED_LATEX_COMMANDS, TEACHER_INTERVAL, normalize_teacher_math,
    normalize_visual_math, unsupported_latex_commands,
)
from .mathematical_consistency import check_canonical_mathematics
from .metadata import MetadataValidationError, extract_assessment_month, resolve_document_metadata
from .structure import MAJOR_QUESTION_BOUNDARY_RE, find_question_ids, flatten_units, observed_document_total, parse_mark_points

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
NS = {"w": W_NS, "m": M_NS}
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PR_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

MARK_TYPES = {
    "method", "accuracy", "answer", "consistent_accuracy", "formula",
    "factorisation", "substitution", "simplification", "statement", "reason",
    "statement_reason", "conclusion", "construction", "given", "graph_feature",
    "selection", "progressive", "answer_only", "other", "other_explicit",
}

DEFAULT_DESCRIPTOR = {
    "method": "method",
    "accuracy": "accuracy",
    "answer": "answer",
    "consistent_accuracy": "answer (CA)",
    "formula": "formula",
    "factorisation": "factorisation",
    "substitution": "substitution",
    "simplification": "simplification",
    "statement": "statement",
    "reason": "reason",
    "statement_reason": "statement / reason",
    "answer_only": "answer only",
    "other_explicit": "other explicit mark",
    "conclusion": "conclusion",
    "construction": "Construction",
    "given": "Given",
    "graph_feature": "graph feature",
    "selection": "selection",
    "progressive": "progressive step",
    "other": "reviewed mark",
}

QUESTION_TOKEN_RE = re.compile(
    r"(?m)(?:^|\n)[ \t]*(\d{1,2}(?:\.\d{1,2}){0,3})\.?(?=\s|$|\t)"
)
OR_LINE_RE = re.compile(r"(?im)^\s*OR\s*$")
TOTAL_RE = re.compile(r"(?i)\bTOTAL\s*[:=-]?\s*(\d{1,3})\b")

SOURCE_CONTENT_ROLES = {
    "question_prompt", "solution_working", "final_answer", "marking_annotation",
    "heading", "subtotal", "visual_answer", "figure", "other",
}
SOLUTION_CONTENT_ROLES = {
    "solution_working", "final_answer", "visual_answer", "figure",
}
PROMPT_OPENING_RE = re.compile(
    r"(?i)^(?:calculate|determine|find|show|prove|evaluate|solve|state|give|"
    r"write|draw|sketch|construct|complete|use|explain|justify|would|what|"
    r"which|how|is|are|does|do)\b"
)
PRINTED_ALLOCATION_TAIL_RE = re.compile(
    r"(?:\(\s*\d{1,2}\s*\)|\[\s*\d{1,3}\s*\])(?:\s|$)", re.I
)


class CanonicalizationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message


def _attr(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _mchild(node: ET.Element | None, name: str) -> ET.Element | None:
    if node is None:
        return None
    return node.find(f"{{{M_NS}}}{name}")


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00a0", " ")).strip()


def safe_source_block_index(value: Any) -> int | None:
    """Normalize an optional immutable source position without inventing one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    return None


def _correction_origin(qdata: dict[str, Any]) -> dict[str, Any] | None:
    overlay = qdata.get("correction_overlay")
    if not isinstance(overlay, dict):
        return None
    correction_id = str(overlay.get("correction_id") or "").strip()
    operation = str(overlay.get("operation") or "").strip()
    if not correction_id or not operation:
        return None
    origin: dict[str, Any] = {
        "correction_id": correction_id,
        "operation": operation,
        "source_block_index": safe_source_block_index(qdata.get("source_block_index")),
    }
    source_id = str(overlay.get("source_id") or "").strip()
    if source_id:
        origin["source_id"] = source_id
    return origin


def _text_to_latex(text: str) -> str:
    text = _collapse(text)
    replacements = {
        "≤": r"\leq{}", "≥": r"\geq{}", "≠": r"\neq{}", "∈": r"\in{}",
        "∞": r"\infty{}", "±": r"\pm{}", "×": r"\times{}", "÷": r"\div{}",
        "→": r"\to{}", "∴": r"\therefore{}", "θ": r"\theta{}", "π": r"\pi{}",
        "°": r"^{\circ}",
    }
    literal_escapes = {
        "\\": r"\backslash{}",
        "%": r"\%",
        "#": r"\#",
        "{": r"\{",
        "}": r"\}",
    }

    # Escape only characters that existed in the source. Generated LaTeX
    # commands must keep their own structural braces intact.
    pieces: list[str] = []
    for char in text:
        if char in replacements:
            pieces.append(replacements[char])
        elif char in literal_escapes:
            pieces.append(literal_escapes[char])
        else:
            pieces.append(char)

    value = "".join(pieces)
    value = re.sub(r"(?i)\bor\b", r"\\text{ or }", value)
    return value.strip()


def _omml_node_to_latex(node: ET.Element) -> str:
    tag = _local(node.tag)

    if tag in {"oMath", "e", "num", "den", "sup", "sub", "deg", "lim", "fName"}:
        ignored = {
            "ctrlPr", "rPr", "sSupPr", "sSubPr", "sSubSupPr", "fPr", "radPr",
            "dPr", "funcPr", "limLowPr", "limUppPr", "naryPr", "accPr", "barPr",
        }
        return "".join(
            _omml_node_to_latex(child)
            for child in list(node)
            if _local(child.tag) not in ignored
        )

    if tag == "r":
        return "".join(
            _omml_node_to_latex(child)
            for child in list(node)
            if _local(child.tag) == "t"
        )

    if tag == "t":
        return _text_to_latex(node.text or "")

    if tag == "sSup":
        base = _omml_node_to_latex(_mchild(node, "e")) if _mchild(node, "e") is not None else ""
        sup = _omml_node_to_latex(_mchild(node, "sup")) if _mchild(node, "sup") is not None else ""
        return f"{{{base}}}^{{{sup}}}"

    if tag == "sSub":
        base = _omml_node_to_latex(_mchild(node, "e")) if _mchild(node, "e") is not None else ""
        sub = _omml_node_to_latex(_mchild(node, "sub")) if _mchild(node, "sub") is not None else ""
        return f"{{{base}}}_{{{sub}}}"

    if tag == "sSubSup":
        base = _omml_node_to_latex(_mchild(node, "e")) if _mchild(node, "e") is not None else ""
        sub = _omml_node_to_latex(_mchild(node, "sub")) if _mchild(node, "sub") is not None else ""
        sup = _omml_node_to_latex(_mchild(node, "sup")) if _mchild(node, "sup") is not None else ""
        return f"{{{base}}}_{{{sub}}}^{{{sup}}}"

    if tag == "f":
        num = _mchild(node, "num")
        den = _mchild(node, "den")
        return rf"\frac{{{_omml_node_to_latex(num) if num is not None else ''}}}{{{_omml_node_to_latex(den) if den is not None else ''}}}"

    if tag == "rad":
        expr = _mchild(node, "e")
        deg = _mchild(node, "deg")
        deg_hide = node.find(f".//{{{M_NS}}}degHide")
        expr_latex = _omml_node_to_latex(expr) if expr is not None else ""
        if deg is not None and deg_hide is None:
            degree = _omml_node_to_latex(deg).strip()
            if degree:
                return rf"\sqrt[{degree}]{{{expr_latex}}}"
        return rf"\sqrt{{{expr_latex}}}"

    if tag == "d":
        expr = _mchild(node, "e")
        props = _mchild(node, "dPr")
        beg, end = "(", ")"
        if props is not None:
            beg_node = _mchild(props, "begChr")
            end_node = _mchild(props, "endChr")
            if beg_node is not None:
                beg = beg_node.get(_attr(M_NS, "val")) or beg
            if end_node is not None:
                end = end_node.get(_attr(M_NS, "val")) or end
        escaped = {"{": r"\{", "}": r"\}"}
        return (
            rf"\left{escaped.get(beg, beg)}"
            + (_omml_node_to_latex(expr) if expr is not None else "")
            + rf"\right{escaped.get(end, end)}"
        )

    if tag == "func":
        fname = _mchild(node, "fName")
        expr = _mchild(node, "e")
        return (
            (_omml_node_to_latex(fname) if fname is not None else "")
            + (_omml_node_to_latex(expr) if expr is not None else "")
        )

    if tag == "limLow":
        expr = _mchild(node, "e")
        lim = _mchild(node, "lim")
        return f"{{{_omml_node_to_latex(expr) if expr is not None else ''}}}_{{{_omml_node_to_latex(lim) if lim is not None else ''}}}"

    if tag == "limUpp":
        expr = _mchild(node, "e")
        lim = _mchild(node, "lim")
        return f"{{{_omml_node_to_latex(expr) if expr is not None else ''}}}^{{{_omml_node_to_latex(lim) if lim is not None else ''}}}"

    if tag == "nary":
        props = _mchild(node, "naryPr")
        symbol = "∑"
        if props is not None:
            chr_node = _mchild(props, "chr")
            if chr_node is not None:
                symbol = chr_node.get(_attr(M_NS, "val")) or symbol
        operator = {"∑": r"\sum", "∫": r"\int", "∏": r"\prod"}.get(symbol, _text_to_latex(symbol))
        sub = _mchild(node, "sub")
        sup = _mchild(node, "sup")
        expr = _mchild(node, "e")
        value = operator
        if sub is not None and _omml_node_to_latex(sub).strip():
            value += f"_{{{_omml_node_to_latex(sub)}}}"
        if sup is not None and _omml_node_to_latex(sup).strip():
            value += f"^{{{_omml_node_to_latex(sup)}}}"
        if expr is not None:
            value += " " + _omml_node_to_latex(expr)
        return value

    if tag == "acc":
        props = _mchild(node, "accPr")
        symbol = None
        if props is not None:
            chr_node = _mchild(props, "chr")
            if chr_node is not None:
                symbol = chr_node.get(_attr(M_NS, "val"))
        expr = _mchild(node, "e")
        content = _omml_node_to_latex(expr) if expr is not None else ""
        if symbol in {"¯", "‾"}:
            return rf"\bar{{{content}}}"
        if symbol == "→":
            return rf"\vec{{{content}}}"
        return rf"\hat{{{content}}}"

    if tag == "bar":
        expr = _mchild(node, "e")
        return rf"\bar{{{_omml_node_to_latex(expr) if expr is not None else ''}}}"

    if tag.endswith("Pr") or tag in {
        "ctrlPr", "sty", "scr", "chr", "begChr", "endChr", "degHide", "limLoc"
    }:
        return ""

    raise CanonicalizationError(
        "MATH_OMML_UNSUPPORTED",
        f"Unsupported Office Math element {tag!r} was encountered.",
    )


def omml_to_latex(omml: str) -> str:
    try:
        root = ET.fromstring(omml)
    except ET.ParseError as exc:
        raise CanonicalizationError(
            "MATH_OMML_INVALID",
            "An Office Math expression could not be parsed.",
        ) from exc
    latex = _collapse(_omml_node_to_latex(root))
    validate_latex_subset(latex)
    return latex


def validate_latex_subset(latex: str) -> None:
    if not latex.strip():
        raise CanonicalizationError("MATH_EMPTY", "Canonical mathematics is empty.")
    depth = 0
    for index, ch in enumerate(latex):
        escaped = index > 0 and latex[index - 1] == "\\"
        if ch == "{" and not escaped:
            depth += 1
        elif ch == "}" and not escaped:
            depth -= 1
            if depth < 0:
                raise CanonicalizationError("MATH_BRACES", "Canonical mathematics has unbalanced braces.")
    if depth:
        raise CanonicalizationError("MATH_BRACES", "Canonical mathematics has unbalanced braces.")

    unsupported = unsupported_latex_commands(latex)
    if unsupported:
        raise CanonicalizationError(
            "MATH_COMMAND_UNSUPPORTED",
            f"Canonical mathematics contains unsupported command \\{unsupported[0]}.",
        )


def _looks_math_like(text: str) -> bool:
    value = _collapse(text)
    if not value:
        return False
    if any(symbol in value for symbol in ["=", "≤", "≥", "≠", "∈", "±", "√", "∞"]):
        return True
    return bool(re.search(r"\b\d+[xykabcp]\b|[xykabcp]\s*[+\-*/]\s*\d", value, re.I))


def plain_math_to_latex(text: str) -> str:
    latex = _text_to_latex(text)
    latex = latex.replace("²", "^{2}").replace("³", "^{3}")
    validate_latex_subset(latex)
    return latex


def _docx_page_map(source_bytes: bytes) -> tuple[dict[tuple[int, int | None, int | None, int], int], int]:
    page_map: dict[tuple[int, int | None, int | None, int], int] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(source_bytes)) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
    except Exception:
        return page_map, 1

    body = root.find("w:body", NS)
    if body is None:
        return page_map, 1

    page = 1
    unit_index = 0
    for child in list(body):
        if child.tag == _attr(W_NS, "p"):
            page_map[(unit_index, None, None, 0)] = page
            page += len(child.findall(".//w:lastRenderedPageBreak", NS))
            unit_index += 1
        elif child.tag == _attr(W_NS, "tbl"):
            for row_index, row in enumerate(child.findall("./w:tr", NS)):
                for cell_index, cell in enumerate(row.findall("./w:tc", NS)):
                    for paragraph_index, paragraph in enumerate(cell.findall("./w:p", NS)):
                        page_map[(unit_index, row_index, cell_index, paragraph_index)] = page
                        page += len(paragraph.findall(".//w:lastRenderedPageBreak", NS))
            unit_index += 1
    return page_map, max(1, page)


def _docx_asset_map(
    source_bytes: bytes,
) -> tuple[dict[tuple[int, int | None, int | None, int], list[str]], list[dict[str, Any]]]:
    drawing_map: dict[tuple[int, int | None, int | None, int], list[str]] = {}
    assets: dict[str, dict[str, Any]] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(source_bytes)) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
            rel_root = ET.fromstring(archive.read("word/_rels/document.xml.rels"))
            rel_map = {
                rel.get("Id"): rel.get("Target")
                for rel in list(rel_root)
                if rel.get("Id") and rel.get("Target")
            }
            body = root.find("w:body", NS)
            if body is None:
                return drawing_map, []

            unit_index = 0
            for child in list(body):
                if child.tag == _attr(W_NS, "p"):
                    anchors = [(None, None, 0, child)]
                elif child.tag == _attr(W_NS, "tbl"):
                    anchors = []
                    for row_index, row in enumerate(child.findall("./w:tr", NS)):
                        for cell_index, cell in enumerate(row.findall("./w:tc", NS)):
                            for paragraph_index, paragraph in enumerate(cell.findall("./w:p", NS)):
                                anchors.append((row_index, cell_index, paragraph_index, paragraph))
                else:
                    continue

                for row_index, cell_index, paragraph_index, paragraph in anchors:
                    ids: list[str] = []
                    for blip in paragraph.findall(f".//{{{A_NS}}}blip"):
                        rel_id = blip.get(_attr(R_NS, "embed"))
                        target = rel_map.get(rel_id)
                        if not rel_id or not target:
                            continue
                        package_path = "word/" + target.lstrip("/")
                        try:
                            blob = archive.read(package_path)
                        except KeyError:
                            continue
                        digest = hashlib.sha256(blob).hexdigest()
                        asset_id = "asset_" + digest[:16]
                        suffix = package_path.rsplit(".", 1)[-1].lower() if "." in package_path else "bin"
                        mime = {
                            "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                            "gif": "image/gif", "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff",
                            "emf": "image/emf", "wmf": "image/wmf",
                        }.get(suffix, "application/octet-stream")
                        assets[asset_id] = {
                            "asset_id": asset_id,
                            "source_file_id": "source_1",
                            "relationship_id": rel_id,
                            "package_path": package_path,
                            "sha256": digest,
                            "size_bytes": len(blob),
                            "mime_type": mime,
                        }
                        ids.append(asset_id)
                    if ids:
                        drawing_map[(unit_index, row_index, cell_index, paragraph_index)] = ids
                unit_index += 1
    except Exception:
        return {}, []
    return drawing_map, list(assets.values())


def _source_records(
    normalized: dict[str, Any],
    source_bytes: bytes,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    content = normalized["content"]
    units = content.get("units")
    if units is None:
        records = []
        for block_index, block in enumerate(flatten_units(normalized)):
            text = block["source"]
            if not text.strip():
                continue
            records.append({
                "block_index": block_index,
                "source_text": text,
                "marking_text": "",
                "allocation_text": "",
                "paragraphs": [{
                    "text": text,
                    "equations": [],
                    "content_role": "other",
                    "source_ref": {"file_id": "source_1", "page": int(block.get("page") or 1)},
                }],
            })
        return records, max([p.get("page", 1) for p in content.get("pages", [])] or [1]), []

    page_map, page_count = _docx_page_map(source_bytes)
    media_entities = list(content.get("media_entities") or [])
    drawing_map: dict[tuple[int, int | None, int | None, int], list[str]] = {}
    row_media: dict[tuple[int, int | None], list[str]] = {}
    assets_by_id: dict[str, dict[str, Any]] = {}
    for entity in media_entities:
        asset_id = str(entity.get("asset_id") or "")
        if not asset_id:
            continue
        unit_index = int(entity.get("source_unit_index") or 0)
        row_index = entity.get("table_row_index")
        cell_index = entity.get("cell_index")
        paragraph_index = int(entity.get("paragraph_index") or 0)
        anchor = (unit_index, row_index, cell_index, paragraph_index)
        drawing_map.setdefault(anchor, []).append(asset_id)
        row_media.setdefault((unit_index, row_index), []).append(asset_id)
        page = page_map.get(anchor, 1)
        raw_anchor = dict(entity.get("raw_anchor") or {})
        assets_by_id.setdefault(asset_id, {
            "asset_id": asset_id,
            "source_file_id": "source_1",
            "relationship_id": entity.get("relationship_id"),
            "package_path": entity.get("package_path"),
            "sha256": entity.get("sha256"),
            "size_bytes": entity.get("size_bytes"),
            "mime_type": entity.get("mime_type"),
            "pixel_width": entity.get("pixel_width"),
            "pixel_height": entity.get("pixel_height"),
            "media_class": entity.get("media_class") or "unresolved_media",
            "cell_role": entity.get("cell_role"),
            "source_block_index": entity.get("source_block_index"),
            "source_anchor": {**raw_anchor, "page": page},
        })
    assets = list(assets_by_id.values())
    records: list[dict[str, Any]] = []
    block_index = 0

    for unit_index, unit in enumerate(units):
        if unit.get("type") == "paragraph":
            text = unit.get("text", "")
            media_assets = row_media.get((unit_index, None), [])
            if text.strip() or media_assets:
                records.append({
                    "block_index": block_index,
                    "source_text": text,
                    "marking_text": "",
                    "allocation_text": "",
                    "paragraphs": [{
                        "text": text,
                        "segments": unit.get("segments") or [],
                        "equations": unit.get("equations") or [],
                        "drawing_assets": drawing_map.get((unit_index, None, None, 0), []),
                        "content_role": "other",
                        "source_ref": {
                            "file_id": "source_1",
                            "page": page_map.get((unit_index, None, None, 0), 1),
                            "docx_anchor": {"unit_index": unit_index, "paragraph_index": 0},
                        },
                    }],
                    "media_assets": media_assets,
                    "unit_index": unit_index,
                    "row_index": None,
                })
                block_index += 1
            continue

        if unit.get("type") != "table":
            continue

        for row_index, row in enumerate(unit.get("rows", [])):
            cells = [cell.get("text", "") for cell in row]
            media_assets = row_media.get((unit_index, row_index), [])
            if not any(cell.strip() for cell in cells) and not media_assets:
                continue

            if len(cells) == 1:
                source_cell_indexes = [0]
                marking_text = ""
                allocation_text = ""
            elif len(cells) == 2:
                source_cell_indexes = [0]
                marking_text = cells[1]
                allocation_text = cells[1]
            elif len(cells) == 3:
                source_cell_indexes = [0, 1]
                marking_text = cells[2]
                allocation_text = cells[2]
            else:
                source_cell_indexes = list(range(0, len(cells) - 2))
                marking_text = cells[-2]
                allocation_text = cells[-1]

            paragraphs: list[dict[str, Any]] = []
            has_separate_answer_cell = len(source_cell_indexes) >= 2
            for cell_index in source_cell_indexes:
                cell = row[cell_index]
                for paragraph_index, paragraph in enumerate(cell.get("paragraphs", [])):
                    text = paragraph.get("text", "")
                    drawing_assets = drawing_map.get((unit_index, row_index, cell_index, paragraph_index), [])
                    if not text.strip() and not paragraph.get("equations") and not drawing_assets:
                        continue
                    paragraphs.append({
                        "text": text,
                        "segments": paragraph.get("segments") or [],
                        "equations": paragraph.get("equations") or [],
                        "drawing_assets": drawing_assets,
                        "content_role": (
                            "question_prompt"
                            if has_separate_answer_cell and cell_index == source_cell_indexes[0]
                            else "solution_working"
                            if has_separate_answer_cell
                            else "other"
                        ),
                        "source_ref": {
                            "file_id": "source_1",
                            "page": page_map.get((unit_index, row_index, cell_index, paragraph_index), 1),
                            "docx_anchor": {
                                "unit_index": unit_index,
                                "row_index": row_index,
                                "cell_index": cell_index,
                                "paragraph_index": paragraph_index,
                            },
                        },
                    })

            records.append({
                "block_index": block_index,
                "source_text": "\n".join(cells[i] for i in source_cell_indexes),
                "marking_text": marking_text,
                "allocation_text": allocation_text,
                "paragraphs": paragraphs,
                "media_assets": media_assets,
                "unit_index": unit_index,
                "row_index": row_index,
            })
            block_index += 1

    return records, page_count, assets


def _all_normalized_text(normalized: dict[str, Any]) -> str:
    content = normalized["content"]
    if content.get("units") is None:
        return "\n".join(page.get("effective_text", "") for page in content.get("pages", []))
    chunks: list[str] = []
    for unit in content.get("units", []):
        if unit.get("type") == "paragraph":
            chunks.append(unit.get("text", ""))
        elif unit.get("type") == "table":
            for row in unit.get("rows", []):
                chunks.extend(cell.get("text", "") for cell in row)
    return "\n".join(chunks)


def _slice_ordered_segments(
    segments: list[dict[str, Any]],
    start: int,
    end: int,
) -> list[dict[str, Any]]:
    if end <= start:
        return []
    result: list[dict[str, Any]] = []
    cursor = 0
    for segment in segments:
        value = str(segment.get("text") or "")
        seg_start = cursor
        seg_end = cursor + len(value)
        cursor = seg_end
        if seg_end <= start or seg_start >= end:
            continue
        left = max(start, seg_start) - seg_start
        right = min(end, seg_end) - seg_start
        if segment.get("type") == "math":
            # Question identifiers live in ordinary text in the controlled
            # benchmarks. If a boundary ever cuts an equation, preserve the
            # complete equation rather than fabricate partial mathematics.
            if left == 0 and right == len(value):
                result.append(dict(segment))
            else:
                result.append(dict(segment))
        else:
            piece = value[left:right]
            if piece:
                item = dict(segment)
                item["text"] = piece
                result.append(item)
    return result


def _paragraph_from_slice(
    paragraph: dict[str, Any],
    start: int,
    end: int,
    *,
    keep_drawings: bool,
) -> dict[str, Any] | None:
    ordered = paragraph.get("segments") or []
    if not ordered:
        text = str(paragraph.get("text") or "")[start:end]
        if not text.strip() and not (keep_drawings and paragraph.get("drawing_assets")):
            return None
        return {
            **paragraph,
            "text": text,
            "drawing_assets": paragraph.get("drawing_assets") or [] if keep_drawings else [],
        }

    sliced = _slice_ordered_segments(ordered, start, end)
    text = "".join(str(item.get("text") or "") for item in sliced)
    equations = [
        {"text": item.get("text") or "", "omml": item.get("omml") or ""}
        for item in sliced
        if item.get("type") == "math"
    ]
    drawings = paragraph.get("drawing_assets") or [] if keep_drawings else []
    if not text.strip() and not equations and not drawings:
        return None
    return {
        **paragraph,
        "text": text,
        "segments": sliced,
        "equations": equations,
        "drawing_assets": drawings,
    }


def _looks_like_question_prompt(text: str) -> bool:
    """Recognise prompt-shaped content using combined structural evidence.

    No individual verb is authoritative. A prompt needs an interrogative or
    instruction shape together with a question mark or printed allocation.
    """
    value = _collapse(text)
    if not value:
        return False
    prompt_shape = bool(PROMPT_OPENING_RE.match(value)) or "?" in value
    allocation = bool(PRINTED_ALLOCATION_TAIL_RE.search(value))
    return prompt_shape and ("?" in value or allocation)


def _looks_like_source_solution(segment: dict[str, Any]) -> bool:
    if segment.get("equations") or segment.get("drawing_assets"):
        return True
    ordered = segment.get("segments") or []
    if any(item.get("type") == "math" for item in ordered):
        return True
    text = _collapse(segment.get("text", ""))
    if not text:
        return False
    if re.search(r"(?:=|≈|≠|≤|≥|⇒|∴|\btherefore\b)", text, re.I):
        return True
    if re.match(r"(?i)^(?:yes|no)\b", text) and len(text.split()) > 1:
        return True
    if re.search(r"(?i)\b(?:answer|solution|working)\b", text):
        return True
    return False


def _classified_source_segment(segment: dict[str, Any]) -> dict[str, Any]:
    """Attach the controlled content role used by canonical selection."""
    result = dict(segment)
    explicit = str(result.get("content_role") or "").strip()
    if explicit in SOURCE_CONTENT_ROLES and explicit != "other":
        return result
    text = str(result.get("text") or "")
    if MAJOR_QUESTION_BOUNDARY_RE.fullmatch(text.strip()):
        result["content_role"] = "heading"
    elif _looks_like_question_prompt(text):
        result["content_role"] = "question_prompt"
    elif _looks_like_source_solution(result):
        result["content_role"] = "solution_working"
    else:
        # Unknown source prose is retained as evidence but cannot silently earn
        # solution completeness. Typed source answers can opt in through a
        # structurally owned answer cell or deterministic answer evidence.
        result["content_role"] = "other"
    return result


def _qid_segments(record: dict[str, Any], qids: list[str]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {qid: [] for qid in qids}
    deepest = sorted(qids, key=lambda value: (value.count("."), len(value)), reverse=True)
    current: str | None = qids[0] if len(qids) == 1 else None

    for paragraph in record["paragraphs"]:
        text = paragraph.get("text", "")
        matches = list(QUESTION_TOKEN_RE.finditer(text))
        headings = list(MAJOR_QUESTION_BOUNDARY_RE.finditer(text))
        terminal_boundaries = [
            match.start()
            for match in re.finditer(r"(?im)^[ \t]*TOTAL\s*[:=-]", text)
        ]
        if not matches:
            if current is not None:
                boundary = min(
                    [heading.start() for heading in headings] + terminal_boundaries
                    or [len(text)]
                )
                prefix = _paragraph_from_slice(
                    paragraph, 0, boundary, keep_drawings=not headings
                )
                if prefix is not None:
                    result.setdefault(current, []).append(
                        _classified_source_segment(prefix)
                    )
                if headings:
                    current = None
            continue

        if current is not None and matches[0].start() > 0:
            prefix_end = min(
                [heading.start() for heading in headings if heading.start() < matches[0].start()]
                or [matches[0].start()]
            )
            prefix = _paragraph_from_slice(
                paragraph,
                0,
                prefix_end,
                keep_drawings=False,
            )
            if prefix is not None:
                result.setdefault(current, []).append(_classified_source_segment(prefix))

        last_matched: str | None = None
        for idx, match in enumerate(matches):
            qid = match.group(1)
            if qid not in result:
                continue
            last_matched = qid
            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
            heading_starts = [
                heading.start() for heading in headings
                if start <= heading.start() < end
            ]
            terminal_starts = [
                boundary for boundary in terminal_boundaries
                if start <= boundary < end
            ]
            if heading_starts or terminal_starts:
                end = min(heading_starts + terminal_starts)
            sliced = _paragraph_from_slice(
                paragraph,
                start,
                end,
                keep_drawings=idx == len(matches) - 1,
            )
            if sliced is not None:
                result[qid].append(_classified_source_segment(sliced))

        if last_matched is not None:
            descendants = [candidate for candidate in deepest if candidate.startswith(last_matched + ".")]
            current = descendants[0] if descendants else last_matched
            if headings and any(heading.start() >= matches[-1].end() for heading in headings):
                current = None
            if any(boundary >= matches[-1].end() for boundary in terminal_boundaries):
                current = None

    return result


def _split_alternative_segments(segments: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    branches: list[list[dict[str, Any]]] = [[]]
    for segment in segments:
        raw_text = str(segment.get("text") or "")
        collapsed = _collapse(raw_text)

        # A source-side OR is structural only when it occupies the whole
        # paragraph or starts the paragraph as a standalone word. This avoids
        # confusing ordinary inline "or" answer notation with competing
        # solution paths.
        match = re.match(r"(?i)^\s*OR\b", raw_text)
        if segment.get("source_alternative_start") and match is None:
            branches.append([segment])
            continue
        if collapsed.upper() == "OR" or match is not None:
            branches.append([])
            if match is not None and match.end() < len(raw_text):
                remainder = _paragraph_from_slice(
                    segment,
                    match.end(),
                    len(raw_text),
                    keep_drawings=True,
                )
                if remainder is not None and _collapse(remainder.get("text", "")):
                    branches[-1].append(remainder)
            continue

        branches[-1].append(segment)

    return [branch for branch in branches if branch] or [[]]


def _source_ref(segment: dict[str, Any]) -> list[dict[str, Any]]:
    ref = segment.get("source_ref")
    return [ref] if isinstance(ref, dict) else []


def _spatial_content(qdata: dict[str, Any]) -> list[dict[str, Any]]:
    spatial_groups = [
        group for group in qdata.get("spatial_visual_groups") or []
        if isinstance(group, dict) and group.get("reliable")
    ]
    return [{
        "text": "",
        "content_role": "figure",
        "source_ref": {"file_id": "source_1", "page": group.get("page")},
        "evidence_order": int(group.get("evidence_order") or 0),
        "interpretation_evidence_id": group.get("primary_step_id"),
        "figure": {
            "asset_id": group.get("asset_id"),
            "semantic_role": "visual_answer",
            "spatial_semantics_required": True,
            "preservation_method": group.get("preservation_method"),
            "spatial_visual_group_id": group.get("spatial_visual_group_id"),
            "source_question_id": (
                qdata.get("source_question_id") or group.get("source_question_id")
            ),
            "owner_question_id": qdata.get("question_id") or group.get("owner_question_id"),
            "source_page": group.get("page"),
            "crop_bounds": group.get("crop_bounds"),
            "owned_bbox": group.get("owned_bbox"),
            "page_bbox": group.get("page_bbox"),
            "evidence_bbox_union": group.get("evidence_bbox_union"),
            "visual_evidence_ids": group.get("visual_evidence_ids"),
            "rendered_asset_ref": group.get("rendered_asset_ref"),
            **({"teacher_confirmed_crop": True} if group.get("teacher_confirmed_crop") is True else {}),
        },
    } for group in spatial_groups]


def _content_segments(
    qdata: dict[str, Any],
    source_segments: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return usable solution evidence while retaining source provenance.

    Prompt and other non-solution source evidence remain available to the item
    audit, but they are never promoted to canonical working here.
    """
    override = qdata.get("content_override")
    if isinstance(override, dict):
        lines: list[str] = []
        raw_solution = override.get("solution_lines")
        if isinstance(raw_solution, list):
            lines.extend(str(line).strip() for line in raw_solution if str(line).strip())
        if lines:
            source_ref = next(
                (segment.get("source_ref") for segment in source_segments if isinstance(segment.get("source_ref"), dict)),
                None,
            )
            return [
                {
                    "text": line,
                    "content_role": "solution_working",
                    "source_ref": source_ref,
                    "teacher_correction_id": override.get("correction_id"),
                }
                for line in lines
            ] + _spatial_content(qdata)

    classified_source = [_classified_source_segment(segment) for segment in source_segments]
    native_figure_source = [
        segment for segment in classified_source
        if segment.get("drawing_assets")
        and str(segment.get("content_role") or "") in SOLUTION_CONTENT_ROLES
    ]
    if native_figure_source:
        return [
            segment for segment in classified_source
            if str(segment.get("content_role") or "") in SOLUTION_CONTENT_ROLES
        ]

    visual_segments = qdata.get("visual_solution_segments")
    visual_content: list[dict[str, Any]] = []
    if isinstance(visual_segments, list):
        visual_content.extend([
            {
                "text": str(segment.get("text") or ""),
                "content_role": "visual_answer",
                "source_ref": segment.get("source_ref"),
                "visual_evidence": {
                    "raw_transcription": segment.get("raw_transcription"),
                    "rendered_asset_ref": segment.get("rendered_asset_ref"),
                    "confidence": segment.get("confidence"),
                },
                "canonical_latex": segment.get("canonical_latex"),
                **({"source_alternative_start": True} if segment.get("source_alternative_start") else {}),
                "evidence_order": int(segment.get("evidence_order") or 0),
                "interpretation_evidence_id": segment.get("interpretation_evidence_id"),
            }
            for segment in visual_segments
            if str(segment.get("text") or "").strip()
        ])
    visual_content.extend(_spatial_content(qdata))
    if visual_content:
        for segment in visual_content:
            figure = segment.get("figure")
            if figure:
                tree = verified_binary_tree(figure, qdata.get("visual_evidence") or [])
                if tree:
                    figure["binary_probability_tree"] = tree
        return sorted(visual_content, key=lambda segment: int(segment.get("evidence_order") or 0))
    return [
        segment for segment in classified_source
        if str(segment.get("content_role") or "") in SOLUTION_CONTENT_ROLES
    ]


def _source_evidence_summary(
    qdata: dict[str, Any],
    source_segments: list[dict[str, Any]],
    selected_segments: list[dict[str, Any]],
) -> dict[str, Any]:
    classified_source = [_classified_source_segment(segment) for segment in source_segments]
    prompt_segments = [
        segment for segment in classified_source
        if segment.get("content_role") == "question_prompt"
    ]
    prompt_text = " ".join(
        _collapse(segment.get("text", "")) for segment in prompt_segments
        if _collapse(segment.get("text", ""))
    )
    override = qdata.get("content_override") or {}
    corrected_prompt = _collapse(override.get("question_text", ""))
    if corrected_prompt:
        prompt_text = corrected_prompt
    source_refs = [
        ref
        for segment in prompt_segments
        for ref in _source_ref(segment)
    ]
    source_page = qdata.get("source_page")
    if source_page is None and source_refs:
        source_page = source_refs[0].get("page")
    return {
        "status": "present" if selected_segments else "missing",
        "source_question_id": str(
            qdata.get("source_question_id") or qdata.get("question_id") or ""
        ),
        "source_block_index": safe_source_block_index(qdata.get("source_block_index")),
        "source_page": source_page,
        "source_character_offset": qdata.get("source_character_offset"),
        "prompt_text": prompt_text or None,
        "prompt_source_refs": source_refs,
        "rejected_content_roles": sorted({
            str(segment.get("content_role") or "other")
            for segment in classified_source
            if segment not in selected_segments
        }),
        "visual_evidence_present": bool(qdata.get("visual_evidence")),
        "usable_visual_evidence_present": bool(
            qdata.get("visual_solution_segments") or qdata.get("spatial_visual_groups")
        ),
        "essential_visual_evidence": list(qdata.get("essential_visual_evidence") or []),
    }


def _unplaced_visual_working(item: dict[str, Any]) -> list[dict[str, Any]]:
    """Locate owned calculation sequences that were kept as comments."""
    crops: dict[str, dict[str, dict[str, Any]]] = {}
    for evidence in item.get("visual_evidence") or []:
        if not isinstance(evidence, dict):
            continue
        math = evidence.get("normalized_math")
        asset = evidence.get("rendered_asset_ref")
        if (evidence.get("kind") == "teacher_comment" and evidence.get("effective") is True
                and evidence.get("association_status") == "owned" and isinstance(math, str)
                and math.strip() and isinstance(asset, str) and asset):
            crops.setdefault(asset, {})[math.strip()] = evidence
    suggestions = []
    for asset, candidates in crops.items():
        if len(candidates) < 2:
            continue
        rows = list(candidates.values())
        suggestions.append({
            "rendered_asset_ref": asset,
            "source_page": rows[0].get("page"),
            "visual_evidence_ids": [entry["evidence_id"] for entry in rows if entry.get("evidence_id")],
            "reason": "solution_role_uncertain",
        })
    return suggestions


def _visual_crop_assets(qmap: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    assets: dict[str, dict[str, Any]] = {}
    for qid, qdata in qmap.items():
        for group in qdata.get("spatial_visual_groups") or []:
            if not isinstance(group, dict) or not group.get("reliable"):
                continue
            raw = group.get("asset") or {}
            asset_id = str(group.get("asset_id") or "")
            storage_path = str(raw.get("path") or group.get("rendered_asset_ref") or "")
            if not asset_id or not storage_path:
                continue
            assets[asset_id] = {
                "asset_id": asset_id,
                "source_file_id": "source_1",
                "storage_path": storage_path,
                "sha256": raw.get("sha256"),
                "size_bytes": raw.get("size_bytes"),
                "mime_type": raw.get("mime_type") or "image/png",
                "pixel_width": raw.get("pixel_width"),
                "pixel_height": raw.get("pixel_height"),
                "media_class": "essential_spatial_answer",
                "owner_question_id": qid,
                "source_question_id": qdata.get("source_question_id") or group.get("source_question_id") or qid,
                "source_page": group.get("page"),
                "crop_bounds": group.get("crop_bounds"),
                "owned_bbox": group.get("owned_bbox"),
                "page_bbox": group.get("page_bbox"),
                "evidence_bbox_union": group.get("evidence_bbox_union"),
                "visual_evidence_ids": group.get("visual_evidence_ids") or [],
                "spatial_visual_group_id": group.get("spatial_visual_group_id"),
                "spatial_semantics_required": True,
                "preservation_method": "source_crop",
            }
    return list(assets.values())


def _marking_text(qdata: dict[str, Any], record: dict[str, Any]) -> str:
    teacher_text = qdata.get("teacher_marking_text")
    return str(teacher_text) if teacher_text is not None else str(record.get("marking_text", ""))


def _blocks_from_segments(
    qid: str,
    alternative_label: str,
    segments: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    safe_qid = qid.replace(".", "_")
    segment_role = "other"

    def add_block(payload: dict[str, Any]) -> None:
        payload["block_id"] = f"b_{safe_qid}_{alternative_label.lower()}_{len(blocks) + 1}"
        payload["source_content_role"] = segment_role
        if segment.get("interpretation_evidence_id"):
            payload["visual_evidence_ids"]=[segment["interpretation_evidence_id"]]
        blocks.append(payload)

    def add_text_block(value: str, refs: list[dict[str, Any]]) -> None:
        text = _collapse(value)
        if not text or re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,2}\.?", text):
            return
        teacher = bool(segment.get("teacher_correction_id"))
        infix = re.match(r"^(?:[A-Za-z]|[+-]?\d+(?:[.,]\d+)?)\s*\\([A-Za-z]+)", text) if teacher else None
        typed_math = teacher and (
            TEACHER_INTERVAL.fullmatch(text) or re.fullmatch(r"\$[^$]+\$", text) or text.startswith("\\")
            or (infix and infix[1] in SUPPORTED_LATEX_COMMANDS)
            or re.match(r"^[+-]?(?:\d+(?:[.,]\d+)?|[A-Za-z])\s*[<>]\s*[+-]?(?:\d|[A-Za-z](?![A-Za-z]))", text)
        )
        if typed_math or _looks_math_like(text):
            try:
                if teacher:
                    latex, error = normalize_teacher_math(text)
                    if error or not latex:
                        raise CanonicalizationError("TEACHER_MATH_NOTATION", "Check the notation in the saved solution.")
                    validate_latex_subset(latex)
                else:
                    latex = plain_math_to_latex(text)
                add_block({
                    "type": "math",
                    "semantic_role": "working",
                    "math": {
                        "source_text": text,
                        "canonical_latex": latex,
                        "presentation_mathml": None,
                        "plain_text": text,
                        "display_mode": "display",
                    },
                    "source_refs": refs,
                    "confidence": {"score": 0.95, "band": "green", "rationale": "Plain mathematical text used only within the approved deterministic subset."},
                    "warnings": ["TEACHER_MATH_SOURCE" if teacher else "PLAIN_MATH_SOURCE"],
                })
            except CanonicalizationError as exc:
                issues.append({
                    "level": "amber",
                    "category": "math_plain_text_ambiguous",
                    "affected_id": qid,
                    "message": exc.public_message,
                })
            return
        add_block({
            "type": "prose",
            "semantic_role": "working",
            "text": text,
            "source_refs": refs,
            "confidence": {"score": 1.0, "band": "green", "rationale": "Source prose preserved verbatim apart from whitespace normalization."},
            "warnings": [],
        })

    for segment in segments:
        segment_role = str(segment.get("content_role") or "other")
        text = _collapse(segment.get("text", ""))
        if segment_role == "figure" and isinstance(segment.get("figure"), dict):
            add_block({
                "type": "figure",
                "semantic_role": "visual_answer",
                "figure": dict(segment["figure"]),
                "source_refs": _source_ref(segment),
                "confidence": {
                    "score": 1.0,
                    "band": "green",
                    "rationale": "Essential spatial evidence preserved from a reliable source crop.",
                },
                "warnings": [],
            })
            continue
        if text.upper() == "OR" and not segment.get("equations"):
            continue
        drawings = segment.get("drawing_assets") or []
        refs = _source_ref(segment)

        visual = segment.get("visual_evidence") or {}
        visual_latex = segment.get("canonical_latex")
        if visual and not visual_latex:
            # Saved visual readings can contain a whole inline equation even
            # when the separate normalized-math field was omitted.
            delimited = re.fullmatch(r"\$([^$]+)\$", text)
            if delimited:
                normalized, _ = normalize_visual_math(delimited[1])
                visual_latex = normalized or delimited[1]
        if isinstance(visual_latex, str) and visual_latex.strip():
            try:
                validate_latex_subset(visual_latex)
            except CanonicalizationError as exc:
                issues.append({
                    "level": "amber",
                    "category": "visual_math_notation_ambiguous",
                    "affected_id": qid,
                    "message": exc.public_message,
                })
                continue
            raw_text = _collapse(visual.get("raw_transcription") or text)
            score = float(visual.get("confidence") or 0.95)
            add_block({
                "type": "math",
                "semantic_role": "working",
                "math": {
                    "source_text": raw_text,
                    "canonical_latex": visual_latex,
                    "presentation_mathml": None,
                    "plain_text": raw_text,
                    "display_mode": "display",
                },
                "source_refs": refs,
                "confidence": {
                    "score": score,
                    "band": "green" if score >= 0.85 else "amber",
                    "rationale": "Visual mathematics passed the closed deterministic notation boundary.",
                },
                "warnings": ["VISUAL_MATH_SOURCE"],
            })
            continue

        for asset_id in drawings:
            add_block({
                "type": "figure",
                "semantic_role": "diagram",
                "figure": {"asset_id": asset_id},
                "source_refs": refs,
                "confidence": {"score": 1.0, "band": "green", "rationale": "Drawing relationship resolved from the DOCX package."},
                "warnings": [],
            })

        ordered = segment.get("segments") or []
        if ordered:
            for inline in ordered:
                inline_type = inline.get("type")
                inline_text = str(inline.get("text") or "")
                if inline_type == "math":
                    source_text = _collapse(inline_text)
                    try:
                        latex = omml_to_latex(str(inline.get("omml") or ""))
                    except CanonicalizationError as exc:
                        issues.append({
                            "level": "red",
                            "category": "math_canonicalization_failed",
                            "affected_id": qid,
                            "message": exc.public_message,
                        })
                        continue
                    add_block({
                        "type": "math",
                        "semantic_role": "working",
                        "math": {
                            "source_text": source_text,
                            "canonical_latex": latex,
                            "presentation_mathml": None,
                            "plain_text": source_text,
                            "display_mode": "display",
                        },
                        "source_refs": refs,
                        "confidence": {"score": 1.0, "band": "green", "rationale": "Derived deterministically from Office Math in original inline order."},
                        "warnings": [],
                    })
                else:
                    add_text_block(inline_text, refs)
            continue

        equations = segment.get("equations") or []
        if equations:
            residual = text
            for equation in equations:
                source_text = _collapse(equation.get("text", ""))
                try:
                    latex = omml_to_latex(equation.get("omml", ""))
                except CanonicalizationError as exc:
                    issues.append({
                        "level": "red",
                        "category": "math_canonicalization_failed",
                        "affected_id": qid,
                        "message": exc.public_message,
                    })
                    continue
                add_block({
                    "type": "math",
                    "semantic_role": "working",
                    "math": {
                        "source_text": source_text,
                        "canonical_latex": latex,
                        "presentation_mathml": None,
                        "plain_text": source_text,
                        "display_mode": "display",
                    },
                    "source_refs": refs,
                    "confidence": {"score": 1.0, "band": "green", "rationale": "Derived deterministically from Office Math."},
                    "warnings": [],
                })
                if source_text and source_text in residual:
                    residual = residual.replace(source_text, "", 1).strip()
            add_text_block(residual, refs)
            continue

        add_text_block(text, refs)

    if blocks:
        for block in reversed(blocks):
            if block["type"] == "math":
                block["semantic_role"] = "answer"
                break
    return blocks


def _semantic_lookup(semantic: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    lookup: dict[tuple[str, int], dict[str, Any]] = {}
    for item in semantic.get("deterministic_results", []) + semantic.get("ai_results", []):
        try:
            lookup[(str(item["question_id"]), int(item["mark_index"]))] = item
        except Exception:
            continue
    return lookup


def _mark_links(mark_type: str, blocks: list[dict[str, Any]], descriptor: str = "") -> list[str]:
    if not blocks:
        return []
    math_blocks = [b for b in blocks if b["type"] == "math"]
    prose_blocks = [b for b in blocks if b["type"] != "math"]
    preferred = math_blocks or blocks

    if re.search(r"\binterval\b", descriptor, re.I) and re.search(r"\bform\b", descriptor, re.I):
        intervals = [block for block in math_blocks if TEACHER_INTERVAL.fullmatch(block["math"]["source_text"])]
        if len(intervals) == 1:
            return [intervals[0]["block_id"]]
    if re.search(r"\bidentify\b.+\bwithin the interval\b", descriptor, re.I):
        counts = [block for block in prose_blocks if re.fullmatch(
            r"hence \d+ (?:values?|calls?)", block.get("text", ""), re.I
        )]
        if len(counts) == 1:
            return [counts[0]["block_id"]]
    probability = re.fullmatch(r"Find (P\([A-Z](?:∩[A-Z])?\))", descriptor, re.I)
    if probability:
        label = probability[1].replace("∩", r"\cap")
        target = [block for block in math_blocks if "".join(block["math"]["canonical_latex"].split()).startswith(
            label + "="
        )]
        if len(target) == 1:
            return [target[0]["block_id"]]
    if re.search(r"\bgive the percentage\b", descriptor, re.I):
        percentage = [block for block in math_blocks if block["math"]["canonical_latex"].endswith(r"\%")]
        if len(percentage) == 1:
            return [percentage[0]["block_id"]]
    if re.search(r"\bconclude independence\b", descriptor, re.I):
        conclusion = [block for block in math_blocks if r"\text{ are independent events}" in
                      block["math"]["canonical_latex"]]
        if len(conclusion) == 1:
            return [conclusion[0]["block_id"]]

    if mark_type in {"answer", "consistent_accuracy", "conclusion", "graph_feature", "selection"}:
        return [preferred[-1]["block_id"]]
    if mark_type == "formula":
        for block in math_blocks:
            latex = block.get("math", {}).get("canonical_latex", "")
            if "\\frac" in latex or "\\sqrt" in latex:
                return [block["block_id"]]
        return [preferred[0]["block_id"]]
    if mark_type == "factorisation":
        factor_blocks = [
            b for b in math_blocks
            if "\\left(" in b.get("math", {}).get("canonical_latex", "")
            or ")(" in b.get("math", {}).get("source_text", "")
        ]
        return [b["block_id"] for b in factor_blocks[-2:]] or [b["block_id"] for b in preferred]
    if mark_type in {"reason", "statement_reason"} and prose_blocks:
        return [prose_blocks[-1]["block_id"]]
    return [b["block_id"] for b in preferred]


def _marking_points_for_alternatives(
    qid: str,
    qdata: dict[str, Any],
    marking_text: str,
    alternative_blocks: list[list[dict[str, Any]]],
    semantic_lookup: dict[tuple[str, int], dict[str, Any]],
    issues: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """
    Build mark points for explicit solution alternatives without conflating
    marking-side partial-credit rules with genuine solution alternatives.

    Three cases are intentionally distinguished:
    1. source and marking both expose OR branches -> pair branch-to-branch;
    2. source exposes OR, marking has one scheme -> apply the shared scheme
       independently to each competing solution branch;
    3. marking exposes OR but source has one solution -> treat lower-mark
       branches as conditional partial-credit rules when Phase 3 already
       established alternative_max arithmetic. Do not manufacture a second
       mathematical solution.
    """
    source_branch_count = max(1, len(alternative_blocks))

    interpreted = qdata.get("primary_source_proof") or qdata.get("marking_interpretation") or qdata.get("teacher_source_scheme")
    if interpreted and any(point.get("alternative",0) for point in qdata.get("mark_points") or []):
        raw_mark_branches=[""]*source_branch_count
        parsed_mark_branches=[[p for p in qdata["mark_points"] if p.get("alternative",0)==index] for index in range(source_branch_count)]
        if any(p.get("alternative",0)>=source_branch_count for p in qdata["mark_points"]):
            issues.append({"level":"amber","category":"alternative_source_marking_conflict","affected_id":qid,
                           "message":"An interpreted marking alternative has no corresponding source solution branch."})
    elif OR_LINE_RE.search(marking_text):
        raw_mark_branches = [
            branch for branch in OR_LINE_RE.split(marking_text)
            if _collapse(branch)
        ]
        parsed_mark_branches = [parse_mark_points(branch) for branch in raw_mark_branches]
    else:
        raw_mark_branches = [marking_text]
        parsed_mark_branches = [qdata.get("mark_points") or []]

    partial_credit_rules: list[dict[str, Any]] = []

    # Conditional accuracy thresholds are mutually exclusive, not additive.
    # Example: 2A for 3 correct answers; 1A for 2 correct answers.
    if (
        source_branch_count == 1
        and len(parsed_mark_branches) == 1
        and qdata.get("mark_calculation_mode") == "conditional_accuracy"
    ):
        conditional_points = list(parsed_mark_branches[0])
        counts = [int(point.get("count") or 0) for point in conditional_points]
        max_total = max(counts or [0])
        observed = qdata.get("printed_marks")
        expected_max = (
            int(observed)
            if observed is not None
            else int(qdata.get("computed_shorthand_marks") or 0)
        )
        if max_total and (not expected_max or max_total == expected_max):
            primary_index = counts.index(max_total)
            primary = conditional_points[primary_index]
            for idx, point in enumerate(conditional_points):
                if idx == primary_index:
                    continue
                count = int(point.get("count") or 0)
                if count <= 0 or count >= max_total:
                    continue
                partial_credit_rules.append({
                    "count": count,
                    "descriptor": _collapse(point.get("descriptor", "")),
                    "source": _collapse(point.get("source", "")),
                })
            parsed_mark_branches = [[primary]]
            raw_mark_branches = [_collapse(primary.get("source", ""))]
        else:
            issues.append({
                "level": "amber",
                "category": "conditional_accuracy_conflict",
                "affected_id": qid,
                "message": (
                    "Conditional accuracy thresholds do not reconcile with the "
                    "observed item total and require review."
                ),
            })

    if (
        source_branch_count == 1
        and len(parsed_mark_branches) > 1
        and qdata.get("mark_calculation_mode") == "alternative_max"
    ):
        totals = [
            sum(int(point.get("count") or 1) for point in branch)
            for branch in parsed_mark_branches
        ]
        max_total = max(totals or [0])
        observed = qdata.get("printed_marks")
        expected_max = (
            int(observed)
            if observed is not None
            else int(qdata.get("computed_shorthand_marks") or 0)
        )

        if max_total and (not expected_max or max_total == expected_max):
            primary_index = totals.index(max_total)
            primary_points = parsed_mark_branches[primary_index]

            for branch_index, (branch, total) in enumerate(
                zip(parsed_mark_branches, totals)
            ):
                if branch_index == primary_index:
                    continue
                if total <= 0 or total >= max_total:
                    continue
                partial_credit_rules.append({
                    "count": total,
                    "descriptor": "; ".join(
                        _collapse(point.get("descriptor", ""))
                        for point in branch
                        if _collapse(point.get("descriptor", ""))
                    ) or _collapse(raw_mark_branches[branch_index]),
                    "source": _collapse(raw_mark_branches[branch_index]),
                })

            parsed_mark_branches = [primary_points]
            raw_mark_branches = [raw_mark_branches[primary_index]]
        else:
            issues.append({
                "level": "amber",
                "category": "alternative_source_marking_conflict",
                "affected_id": qid,
                "message": (
                    "Marking-side alternatives cannot be represented safely as "
                    "conditional partial credit for this single source solution."
                ),
            })

    shared_marking_scheme = (
        source_branch_count > 1
        and len(parsed_mark_branches) == 1
    )
    if shared_marking_scheme:
        parsed_mark_branches = [
            [dict(point) for point in parsed_mark_branches[0]]
            for _ in range(source_branch_count)
        ]
        raw_mark_branches = [
            raw_mark_branches[0]
            for _ in range(source_branch_count)
        ]

    if len(parsed_mark_branches) != source_branch_count:
        issues.append({
            "level": "amber",
            "category": "alternative_source_marking_conflict",
            "affected_id": qid,
            "message": (
                "Source solution and marking columns expose incompatible "
                "alternative structures and require review."
            ),
        })

    result: list[list[dict[str, Any]]] = []
    safe_qid = qid.replace(".", "_")
    correction_origin = _correction_origin(qdata)
    source_optional = (
        safe_source_block_index(qdata.get("source_block_index")) is None
        and correction_origin is not None
        and correction_origin.get("operation") == "insert_missing_child_question"
    )

    for branch_index in range(source_branch_count):
        points = (
            parsed_mark_branches[branch_index]
            if branch_index < len(parsed_mark_branches)
            else []
        )
        blocks = (
            alternative_blocks[branch_index]
            if branch_index < len(alternative_blocks)
            else []
        )
        built: list[dict[str, Any]] = []
        branch_key = "primary" if branch_index == 0 else f"or{branch_index}"

        for point_index, point in enumerate(points):
            if shared_marking_scheme:
                semantic_index = point_index
            else:
                semantic_index = (
                    sum(len(branch) for branch in parsed_mark_branches[:branch_index])
                    + point_index
                )

            sem = semantic_lookup.get((qid, semantic_index), {})
            mark_type = sem.get("semantic_type") or point.get("semantic") or "other"

            raw_descriptor = _collapse(point.get("descriptor", ""))
            # CA wording is itself deterministic marking evidence. Preserve the
            # Phase 4 decision unless the source explicitly marks the point as
            # consistent accuracy, in which case source evidence is authoritative.
            if point.get("code") == "CA" or re.search(r"(?i)\bCA\b", raw_descriptor):
                mark_type = "consistent_accuracy"

            if mark_type not in MARK_TYPES:
                mark_type = "other"

            descriptor = (
                raw_descriptor
                or DEFAULT_DESCRIPTOR[mark_type]
            )
            descriptor = descriptor.replace("✓", "").strip()

            warnings: list[str] = []
            source_shorthand = point.get("source") or None
            if branch_index == 0 and point_index == 0 and partial_credit_rules:
                rule_texts = []
                for rule in partial_credit_rules:
                    desc = _collapse(rule.get("descriptor", ""))
                    count = int(rule.get("count") or 0)
                    if desc and count:
                        plural = "mark" if count == 1 else "marks"
                        rule_texts.append(f"{count} {plural} for {desc}")
                if rule_texts:
                    descriptor = (
                        f"{descriptor}; partial credit: "
                        + "; ".join(rule_texts)
                    )
                    warnings.append("PARTIAL_CREDIT_RULE")
                    raw_rules = [
                        str(rule.get("source") or "")
                        for rule in partial_credit_rules
                        if rule.get("source")
                    ]
                    if raw_rules:
                        source_shorthand = (
                            (source_shorthand + " OR " if source_shorthand else "")
                            + " OR ".join(raw_rules)
                        )

            mark_id = f"m_{safe_qid}_{branch_key}_{point_index + 1}"
            mark = {
                "mark_id": mark_id,
                "type": mark_type,
                "count": int(point.get("count") or 1),
                "descriptor": descriptor,
                "applies_to_block_ids": _mark_links(mark_type, blocks, raw_descriptor),
                "source_shorthand": source_shorthand,
                "consistent_accuracy": {
                    "enabled": mark_type == "consistent_accuracy",
                    "dependency_item_ids": (
                        [
                            _canonical_id_for_qid(match.group(1))
                            for match in re.finditer(
                                r"(?i)\bCA\s+from\s+(\d{1,2}(?:\.\d{1,2}){0,2})\b",
                                descriptor,
                            )
                        ]
                        if mark_type == "consistent_accuracy"
                        else []
                    ),
                },
                "acceptable_variants": [],
                "source_refs": (
                    blocks[-1].get("source_refs", []) if blocks else []
                ),
                "confidence": {
                    "score": float(sem.get("confidence_score", 1.0)),
                    "band": sem.get("band", "green"),
                    "rationale": sem.get(
                        "rationale",
                        "Preserved from interpreted mark semantics.",
                    ),
                },
                "warnings": warnings,
            }
            if correction_origin is not None:
                mark["correction_origin"] = correction_origin
            if point.get("criterion_id"):
                provenance = {"criterion_id":point["criterion_id"],
                                        "solution_evidence_ids":point.get("solution_evidence_ids",[]),
                                        "allocation_evidence_ids":point.get("allocation_evidence_ids",[])}
                if point.get("notation") == "constructed_verified":
                    mark["marking_provenance"] = {**provenance, "origin": "constructed_verified",
                                                  "verification_id": point.get("verification_id")}
                    if point.get("primary_source_annotations"):
                        mark["marking_provenance"]["source_annotations"] = point["primary_source_annotations"]
                else:
                    mark["source_marking"] = {**provenance, "allocation_quote": point.get("source")}
                mark["source_refs"]=point.get("source_refs") or mark["source_refs"]
                proof=set(point.get("solution_evidence_ids") or [])
                mark["applies_to_block_ids"]=[b["block_id"] for b in blocks if proof.intersection(
                    b.get("visual_evidence_ids") or (b.get("figure") or {}).get("visual_evidence_ids") or [])]
            built.append(mark)
            if not blocks and not source_optional:
                issues.append({
                    "level": "red",
                    "category": "mark_link_missing",
                    "affected_id": qid,
                    "message": (
                        f"Mark {mark_id} has no solution block that it can reference."
                    ),
                })
        result.append(built)

    return result


def _canonical_id_for_qid(qid: str) -> str:
    return "q" + qid.replace(".", "_")


def _exception_record(item: dict[str, Any]) -> dict[str, Any]:
    affected = item.get("affected_id")
    affected_ids = []
    if affected:
        for token in str(affected).split(","):
            token = token.strip()
            if re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,2}", token):
                affected_ids.append(_canonical_id_for_qid(token))
            elif token:
                affected_ids.append(token)
    key = f"{item.get('level')}|{item.get('category')}|{affected}|{item.get('message')}"
    exception_id = "ex_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    suggestions = item.get("suggestions") or []
    actions = ["type_edit", "take_photo", "upload_file"]
    if item.get("level") == "amber" and suggestions:
        actions.insert(0, "select_suggestion")
    return {
        "exception_id": exception_id,
        "level": item.get("level", "amber"),
        "category": item.get("category", "other"),
        "affected_ids": affected_ids,
        "message": item.get("message", "Review is required."),
        "suggestions": suggestions,
        "allowed_user_actions": actions,
        "status": "open",
        "resolved_by_correction_id": None,
    }


def _dedupe_issues(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str | None, str]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        key = (str(item.get("category")), item.get("affected_id"), str(item.get("message")))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _build_item_tree(
    major: int,
    qmap: dict[str, dict[str, Any]],
    segments_by_qid: dict[str, list[dict[str, Any]]],
    record_by_block: dict[int, dict[str, Any]],
    semantic_lookup: dict[tuple[str, int], dict[str, Any]],
    issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    qids = sorted(
        [qid for qid in qmap if int(qid.split(".")[0]) == major],
        key=lambda value: tuple(int(part) for part in value.split(".")),
    )
    paths = {qid: tuple(int(part) for part in qid.split(".")) for qid in qids}
    represented = set(paths.values())
    for path in list(represented):
        for depth in range(2, len(path)):
            represented.add(path[:depth])

    children: dict[tuple[int, ...], list[tuple[int, ...]]] = {}
    for path in represented:
        if len(path) >= 2:
            children.setdefault(path[:-1], []).append(path)
    for values in children.values():
        values.sort()

    def build_path(path: tuple[int, ...]) -> dict[str, Any]:
        qid = ".".join(map(str, path))
        qdata = qmap.get(qid)
        child_paths = children.get(path, [])
        item_id = _canonical_id_for_qid(qid)
        context_blocks: list[dict[str, Any]] = []
        alternatives: list[dict[str, Any]] = []
        evidence_summary: dict[str, Any] | None = None

        if qdata is not None:
            source_segments = segments_by_qid.get(qid, [])
            segments = _content_segments(qdata, source_segments)
            evidence_summary = _source_evidence_summary(qdata, source_segments, segments)
            if child_paths:
                override = qdata.get("content_override") or {}
                if override.get("shared_prompt_confirmed") and override.get("question_text"):
                    # Keep the amended common wording once, ahead of both
                    # children. It is context, never scored working.
                    segments = [{
                        "text": override["question_text"], "content_role": "question_prompt",
                        "source_ref": next((s["source_ref"] for s in source_segments if s.get("source_ref")),
                                           {"file_id": "source_1", "page": qdata["source_page"]}),
                    }, *segments]
                context_blocks = _blocks_from_segments(qid, "context", segments, issues)
            else:
                routes = qdata.get("primary_source_routes") if not qdata.get("content_override") else None
                if routes:
                    owned_steps = {segment.get("interpretation_evidence_id"): segment for segment in segments}
                    if None in owned_steps or set(owned_steps) != {step for route in routes for step in route}:
                        issues.append({"level": "red", "category": "primary_source_route_missing", "affected_id": qid,
                                       "message": "Independently moderated source working is missing from its route."})
                        source_branches = _split_alternative_segments(segments)
                    else:
                        source_branches = [[owned_steps[step] for step in route] for route in routes]
                else:
                    source_branches = _split_alternative_segments(segments)
                alt_blocks = [
                    _blocks_from_segments(qid, "primary" if idx == 0 else f"or{idx}", branch, issues)
                    for idx, branch in enumerate(source_branches)
                ]
                source_index = safe_source_block_index(qdata.get("source_block_index"))
                record = record_by_block.get(source_index, {}) if source_index is not None else {}
                mark_branches = _marking_points_for_alternatives(
                    qid,
                    qdata,
                    _marking_text(qdata, record),
                    alt_blocks,
                    semantic_lookup,
                    issues,
                )
                for idx, blocks in enumerate(alt_blocks):
                    label = "PRIMARY" if idx == 0 else "OR"
                    marks = mark_branches[min(idx, len(mark_branches) - 1)] if mark_branches else []
                    alternatives.append({
                        "alternative_id": f"{item_id}_{'primary' if idx == 0 else 'or' + str(idx)}",
                        "label": label,
                        "blocks": blocks,
                        "marking_points": marks,
                        "marks_computed": sum(mark["count"] for mark in marks),
                        "source_refs": blocks[0].get("source_refs", []) if blocks else [],
                    })

        child_items = [build_path(child) for child in child_paths]
        if child_items:
            computed = sum(int(child["marks"]["computed"] or 0) for child in child_items)
        else:
            computed = max([int(alt["marks_computed"]) for alt in alternatives] or [0])
        observed = qdata.get("printed_marks") if qdata else None
        status = "not_applicable"
        if observed is not None:
            status = "match" if int(observed) == computed else "mismatch"
        elif computed:
            status = "missing_observed"

        item = {
            "item_id": item_id,
            "number": qid,
            "context_blocks": context_blocks,
            "children": child_items,
            "alternatives": alternatives,
            "marks": {"observed": observed, "computed": computed, "status": status},
            "source_refs": (context_blocks[0].get("source_refs", []) if context_blocks else (alternatives[0].get("source_refs", []) if alternatives else [])),
            "confidence": {"score": 1.0, "band": "green", "rationale": "Question hierarchy is deterministic after Phase 3 gates."},
            "warnings": [],
        }
        if evidence_summary is not None:
            item["solution_evidence"] = evidence_summary
            if evidence_summary.get("prompt_text"):
                item["source_prompt"] = evidence_summary["prompt_text"]
        if qdata is not None and qdata.get("visual_evidence"):
            item.setdefault("source_prompt", qdata.get("source_preview"))
            item["visual_evidence"] = qdata.get("visual_evidence")
        if qdata is not None and qdata.get("marking_interpretation"):
            item["marking_interpretation"]=qdata["marking_interpretation"]
            if qdata["marking_interpretation"].get("unconfirmed") or not computed or not evidence_summary or evidence_summary.get("status")!="present":
                item["confidence"]={"score":0.5,"band":"amber","rationale":"Marking interpretation or source working requires teacher confirmation."}
        if qdata is not None and qdata.get("primary_source_proof"):
            item["primary_source_proof"] = qdata["primary_source_proof"]
        correction_origin = _correction_origin(qdata) if qdata else None
        if correction_origin is not None:
            item["correction_origin"] = correction_origin
        return item

    top_paths = sorted(children.get((major,), []))
    return [build_path(path) for path in top_paths]


def _iter_items(items: list[dict[str, Any]]):
    for item in items:
        yield item
        yield from _iter_items(item.get("children", []))


def _iter_blocks(items: list[dict[str, Any]]):
    for item in _iter_items(items):
        for block in item.get("context_blocks", []):
            yield block
        for alt in item.get("alternatives", []):
            for block in alt.get("blocks", []):
                yield block


def _find_item(items: list[dict[str, Any]], qid: str) -> dict[str, Any] | None:
    for item in _iter_items(items):
        if str(item.get("number")) == qid:
            return item
    return None


def _block_text(block: dict[str, Any]) -> str:
    if block.get("type") == "math":
        return str((block.get("math") or {}).get("source_text") or "")
    return str(block.get("text") or "")


def _comparison_text(value: str) -> str:
    text = re.sub(
        r"(?im)^[ \t]*QUESTION[ \t]+\d{1,2}[ \t]*[.:-]?[ \t]*$", " ", value
    )
    text = re.sub(r"\(\s*\d{1,2}\s*\)|\[\s*\d{1,3}\s*\]", " ", text)
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _prompt_overlap(prompt: str, blocks: list[dict[str, Any]]) -> bool:
    expected = _comparison_text(prompt)
    actual = _comparison_text(" ".join(_block_text(block) for block in blocks))
    if min(len(expected), len(actual)) < 16:
        return False
    if expected == actual:
        return True
    shorter, longer = sorted((expected, actual), key=len)
    if len(shorter) >= 24 and shorter in longer:
        return True
    return SequenceMatcher(None, expected, actual).ratio() >= 0.9


def _alternative_has_solution_evidence(
    alternative: dict[str, Any], prompt: str | None
) -> tuple[bool, bool]:
    blocks = list(alternative.get("blocks") or [])
    permitted: list[dict[str, Any]] = []
    for block in blocks:
        source_role = str(block.get("source_content_role") or "")
        if source_role in {"question_prompt", "marking_annotation", "heading", "subtotal", "other"}:
            continue
        if source_role in SOLUTION_CONTENT_ROLES or (
            not source_role
            and block.get("semantic_role") in {"working", "answer", "diagram"}
        ):
            permitted.append(block)
    overlaps = bool(prompt and permitted and _prompt_overlap(prompt, permitted))
    return bool(permitted) and not overlaps, overlaps


def _media_precedes_first_source_qid(
    record: dict[str, Any],
    asset: dict[str, Any],
    qids: list[str],
) -> bool:
    if asset.get("cell_role") != "source":
        return False
    anchor = asset.get("source_anchor") or {}
    asset_cell = anchor.get("cell_index")
    asset_paragraph = anchor.get("paragraph_index")
    if asset_cell is None or asset_paragraph is None:
        return False
    qid_set = set(qids)
    for paragraph in record.get("paragraphs", []):
        if not qid_set.intersection(find_question_ids(str(paragraph.get("text") or ""))):
            continue
        source_anchor = (paragraph.get("source_ref") or {}).get("docx_anchor") or {}
        return (
            source_anchor.get("cell_index") == asset_cell
            and int(asset_paragraph) < int(source_anchor.get("paragraph_index") or 0)
        )
    return False


def _single_correction_created_predecessor(
    first_source_qid: str,
    qmap: dict[str, dict[str, Any]],
) -> str | None:
    parts = tuple(int(part) for part in first_source_qid.split("."))
    if len(parts) < 2 or parts[-1] <= 1:
        return None
    parent = parts[:-1]
    inserted_siblings: list[str] = []
    for qid, qdata in qmap.items():
        candidate = tuple(int(part) for part in qid.split("."))
        if len(candidate) != len(parts) or candidate[:-1] != parent:
            continue
        origin = _correction_origin(qdata)
        if (
            origin is not None
            and origin.get("operation") == "insert_missing_child_question"
            and origin.get("source_block_index") is None
            and candidate[-1] < parts[-1]
        ):
            inserted_siblings.append(qid)
    expected = ".".join(map(str, (*parent, parts[-1] - 1)))
    return expected if inserted_siblings == [expected] else None


def _attach_unassigned_media_context(
    questions: list[dict[str, Any]],
    records: list[dict[str, Any]],
    qmap: dict[str, dict[str, Any]],
    assets: list[dict[str, Any]],
) -> None:
    """Attach still-unowned source media through bounded row/question context."""
    used = {
        str((block.get("figure") or {}).get("asset_id"))
        for question in questions
        for block in (
            list(question.get("context_blocks", []))
            + list(_iter_blocks(question.get("items", [])))
        )
        if block.get("type") == "figure"
    }
    asset_map = {str(asset.get("asset_id")): asset for asset in assets}
    record_qids: dict[int, list[str]] = {}
    for record in records:
        block_index = int(record["block_index"])
        record_qids[block_index] = sorted(
            [
                qid for qid, qdata in qmap.items()
                if safe_source_block_index(qdata.get("source_block_index")) == block_index
            ],
            key=lambda value: tuple(int(part) for part in value.split(".")),
        )

    ordered_blocks = sorted(record_qids)
    for record in records:
        block_index = int(record["block_index"])
        qids = record_qids.get(block_index, [])
        for asset_id in record.get("media_assets", []):
            asset_id = str(asset_id)
            if asset_id in used or asset_id not in asset_map:
                continue
            asset = asset_map[asset_id]
            target_qid: str | None = None
            target_major: str | None = None

            if qids:
                majors = {qid.split(".")[0] for qid in qids}
                if len(majors) == 1:
                    target_major = next(iter(majors))
                    first_qid = qids[0]
                    if (
                        _media_precedes_first_source_qid(record, asset, qids)
                    ):
                        target_qid = _single_correction_created_predecessor(first_qid, qmap)
            else:
                for candidate_block in ordered_blocks:
                    if candidate_block <= block_index:
                        continue
                    following = record_qids.get(candidate_block, [])
                    if following:
                        target_major = following[0].split(".")[0]
                        break

            if target_major is None:
                continue
            question = next(
                (entry for entry in questions if str(entry.get("number")) == target_major),
                None,
            )
            if question is None:
                continue
            target_blocks = question.setdefault("context_blocks", [])
            affected = target_major
            if target_qid:
                item = _find_item(question.get("items", []), target_qid)
                if item is not None:
                    target_blocks = item.setdefault("context_blocks", [])
                    affected = target_qid

            anchor = dict(asset.get("source_anchor") or {})
            page = int(anchor.pop("page", 1) or 1)
            target_blocks.append({
                "block_id": f"b_{affected.replace('.', '_')}_context_media_{len(target_blocks) + 1}",
                "type": "figure",
                "semantic_role": (
                    "source_context" if asset.get("media_class") == "substantive_figure"
                    else "unresolved_source_raster"
                ),
                "figure": {
                    "asset_id": asset_id,
                    "media_class": asset.get("media_class") or "unresolved_media",
                },
                "source_refs": [{
                    "file_id": "source_1",
                    "page": page,
                    "docx_anchor": anchor,
                }],
                "confidence": {
                    "score": 1.0,
                    "band": "green",
                    "rationale": "Media ownership derived from the same source row or the immediately following question context.",
                },
                "warnings": (["UNRESOLVED_SOURCE_RASTER"] if asset.get("media_class") != "substantive_figure" else []),
            })
            used.add(asset_id)


def _iter_marks(items: list[dict[str, Any]]):
    for item in _iter_items(items):
        for alt in item.get("alternatives", []):
            for mark in alt.get("marking_points", []):
                yield mark


def validate_canonical(memo: dict[str, Any]) -> dict[str, Any]:
    """
    Deterministic validator for the controlled Interpretation Schema v1.0.

    The explanatory Drive schema is currently the controlled baseline; the
    machine-readable companion JSON file is not available. These checks
    therefore implement the named cross-object invariants without pretending to
    replace the missing normative JSON Schema.
    """
    issues: list[dict[str, Any]] = []
    ids: list[str] = []

    required_root = {
        "schema_version", "document_id", "status", "source", "document_metadata",
        "render_profile", "notes", "questions", "totals", "exceptions",
        "corrections", "audit",
    }
    missing_root = sorted(required_root - set(memo))
    if missing_root:
        issues.append({
            "level": "red",
            "category": "schema_shape_invalid",
            "affected_id": None,
            "message": "Canonical root is missing required fields: " + ", ".join(missing_root) + ".",
        })

    source = memo.get("source") or {}
    source_files = source.get("files") or []
    file_ids = {
        str(item.get("file_id"))
        for item in source_files
        if item.get("file_id")
    }
    ids.extend(sorted(file_ids))
    page_limits = {
        str(item.get("file_id")): int(item.get("page_count") or 0)
        for item in source_files
        if item.get("file_id")
    }
    known_item_numbers = {
        str(item.get("number"))
        for question in memo.get("questions", [])
        for item in _iter_items(question.get("items", []))
    }

    def valid_bbox(value: Any) -> list[float] | None:
        if not isinstance(value, list) or len(value) != 4:
            return None
        try:
            box = [float(part) for part in value]
        except (TypeError, ValueError):
            return None
        if not all(part == part and abs(part) != float("inf") for part in box):
            return None
        return box if box[2] > box[0] and box[3] > box[1] else None

    def positive_int(value: Any) -> int | None:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    asset_ids: set[str] = set()
    asset_by_id: dict[str, dict[str, Any]] = {}
    for asset in source.get("assets") or []:
        asset_id = asset.get("asset_id")
        if asset_id:
            ids.append(str(asset_id))
            asset_ids.add(str(asset_id))
            asset_by_id[str(asset_id)] = asset
        source_file_id = asset.get("source_file_id")
        if source_file_id and source_file_id not in file_ids:
            issues.append({
                "level": "red",
                "category": "asset_source_unresolved",
                "affected_id": str(asset_id) if asset_id else None,
                "message": "A figure asset refers to an unknown source file.",
            })
        if asset.get("preservation_method") == "source_crop":
            path = str(asset.get("storage_path") or "")
            crop = valid_bbox(asset.get("crop_bounds"))
            owned = valid_bbox(asset.get("owned_bbox"))
            page_box = valid_bbox(asset.get("page_bbox"))
            evidence_union = valid_bbox(asset.get("evidence_bbox_union"))
            owner = str(asset.get("owner_question_id") or "")
            invalid = []
            if not path.startswith("internal/visual/") or ".." in path.split("/"):
                invalid.append("storage_path")
            if not re.fullmatch(r"[0-9a-f]{64}", str(asset.get("sha256") or "")):
                invalid.append("sha256")
            if positive_int(asset.get("size_bytes")) is None:
                invalid.append("size_bytes")
            if (
                positive_int(asset.get("pixel_width")) is None
                or positive_int(asset.get("pixel_height")) is None
            ):
                invalid.append("pixel_dimensions")
            if owner not in known_item_numbers:
                invalid.append("owner")
            try:
                source_page = int(asset.get("source_page"))
            except (TypeError, ValueError):
                source_page = 0
            source_page_limit = page_limits.get(str(asset.get("source_file_id") or ""), 0)
            if source_page < 1 or (source_page_limit and source_page > source_page_limit):
                invalid.append("source_page")
            if crop is None or owned is None or page_box is None or not (
                page_box[0] <= crop[0] < crop[2] <= page_box[2]
                and page_box[1] <= crop[1] < crop[3] <= page_box[3]
                and page_box[0] <= owned[0] < owned[2] <= page_box[2]
                and page_box[1] <= owned[1] < owned[3] <= page_box[3]
            ):
                invalid.append("crop_bounds")
            elif (
                (crop[2] - crop[0]) * (crop[3] - crop[1])
                / ((page_box[2] - page_box[0]) * (page_box[3] - page_box[1]))
                > 0.75
            ):
                invalid.append("crop_extent")
            if evidence_union is None or owned is None or not (
                owned[0] <= evidence_union[0] < evidence_union[2] <= owned[2]
                and owned[1] <= evidence_union[1] < evidence_union[3] <= owned[3]
            ):
                invalid.append("evidence_bounds")
            if not asset.get("spatial_visual_group_id") or not asset.get("visual_evidence_ids"):
                invalid.append("spatial_provenance")
            if invalid:
                issues.append({
                    "level": "red",
                    "category": "essential_visual_asset_invalid",
                    "affected_id": owner or str(asset_id or ""),
                    "message": (
                        "A preserved spatial figure asset failed deterministic "
                        "provenance or bounds validation."
                    ),
                    "suggestions": [{"invalid_fields": invalid}],
                })

    def validate_source_refs(
        refs: list[dict[str, Any]] | None,
        *,
        affected_id: str | None,
    ) -> None:
        for ref in refs or []:
            file_id = ref.get("file_id")
            if file_id not in file_ids:
                issues.append({
                    "level": "red",
                    "category": "source_ref_unresolved",
                    "affected_id": affected_id,
                    "message": "A canonical source reference points to an unknown source file.",
                })
                continue
            page = ref.get("page")
            limit = page_limits.get(str(file_id), 0)
            if page is not None:
                try:
                    page_num = int(page)
                except Exception:
                    page_num = 0
                if page_num < 1 or (limit and page_num > limit):
                    issues.append({
                        "level": "red",
                        "category": "source_ref_page_invalid",
                        "affected_id": affected_id,
                        "message": "A canonical source reference contains an invalid page number.",
                    })

    ordered_items: list[dict[str, Any]] = []
    item_question_major: dict[str, str] = {}
    for question in memo.get("questions", []):
        for item in _iter_items(question.get("items", [])):
            ordered_items.append(item)
            item_question_major[item["item_id"]] = str(question.get("number"))

    item_order = {
        str(item["item_id"]): index
        for index, item in enumerate(ordered_items)
    }
    item_ids = set(item_order)

    for question in memo.get("questions", []):
        question_id = str(question["question_id"])
        question_number = str(question["number"])
        ids.append(question_id)
        validate_source_refs(question.get("source_refs"), affected_id=question_number)
        for block in question.get("context_blocks", []):
            block_id = str(block.get("block_id") or "")
            if block_id:
                ids.append(block_id)
            validate_source_refs(block.get("source_refs"), affected_id=question_number)
            if block.get("type") == "figure":
                asset_id = (block.get("figure") or {}).get("asset_id")
                if asset_id not in asset_ids:
                    issues.append({
                        "level": "red",
                        "category": "asset_unresolved",
                        "affected_id": question_number,
                        "message": f"Figure block {block_id} references an unknown asset.",
                    })

        try:
            major_number = int(question_number)
        except Exception:
            major_number = None

        top_items = question.get("items", [])
        for item in _iter_items(top_items):
            item_id = str(item["item_id"])
            item_number = str(item["number"])
            ids.append(item_id)
            validate_source_refs(item.get("source_refs"), affected_id=item_number)

            if major_number is not None:
                try:
                    number_parts = tuple(int(part) for part in item_number.split("."))
                except Exception:
                    number_parts = ()
                if not number_parts or number_parts[0] != major_number:
                    issues.append({
                        "level": "red",
                        "category": "number_tree_invalid",
                        "affected_id": item_number,
                        "message": f"Item {item_number} does not belong to Question {major_number}.",
                    })

            children = item.get("children", [])
            for child in children:
                child_number = str(child.get("number") or "")
                if not child_number.startswith(item_number + "."):
                    issues.append({
                        "level": "red",
                        "category": "number_tree_invalid",
                        "affected_id": child_number or item_number,
                        "message": (
                            f"Child item {child_number or '[missing]'} does not match "
                            f"parent hierarchy {item_number}."
                        ),
                    })

            alternatives = item.get("alternatives", [])
            computed = int(item.get("marks", {}).get("computed") or 0)
            correction_origin = item.get("correction_origin") or {}
            source_optional = (
                correction_origin.get("operation") == "insert_missing_child_question"
                and bool(correction_origin.get("correction_id"))
                and "source_block_index" in correction_origin
                and correction_origin.get("source_block_index") is None
            )
            evidence = item.get("solution_evidence") or {}
            prompt = str(evidence.get("prompt_text") or item.get("source_prompt") or "").strip()
            alternative_checks = [
                _alternative_has_solution_evidence(alternative, prompt)
                for alternative in alternatives
                if alternative.get("label") != "NOTE_ONLY"
            ]
            prompt_overlap = any(overlap for _, overlap in alternative_checks)
            has_solution_evidence = any(valid for valid, _ in alternative_checks)
            essential_groups = list(evidence.get("essential_visual_evidence") or [])
            figure_group_ids = {
                str((block.get("figure") or {}).get("spatial_visual_group_id") or "")
                for alternative in alternatives
                for block in alternative.get("blocks") or []
                if block.get("type") == "figure"
            }
            unresolved_essential = [
                group for group in essential_groups
                if not group.get("reliable")
                or str(group.get("spatial_visual_group_id") or "") not in figure_group_ids
            ]
            if not children and computed > 0 and unresolved_essential:
                issues.append({
                    "level": "red",
                    "category": "essential_visual_preservation_required",
                    "affected_id": item_number,
                    "message": (
                        f"Spatial answer evidence for {item_number} could not be "
                        "preserved as a reliable source-backed figure."
                    ),
                    "suggestions": [{
                        "spatial_visual_group_ids": [
                            group.get("spatial_visual_group_id")
                            for group in unresolved_essential
                        ],
                        "reason": [
                            group.get("reliability_failures") or ["canonical_figure_missing"]
                            for group in unresolved_essential
                        ],
                    }],
                })
            if not children and computed > 0 and prompt_overlap:
                issues.append({
                    "level": "red",
                    "category": "question_prompt_used_as_solution",
                    "affected_id": item_number,
                    "message": (
                        f"Scored leaf {item_number} repeats its source question "
                        "prompt as solution content."
                    ),
                    "suggestions": [{
                        "source_question_id": evidence.get("source_question_id") or item_number,
                        "source_block_index": evidence.get("source_block_index"),
                        "source_page": evidence.get("source_page"),
                        "reason": "prompt_solution_overlap",
                    }],
                })
            if not children and computed > 0 and not has_solution_evidence:
                issues.append({
                    "level": "red",
                    "category": "leaf_solution_missing",
                    "affected_id": item_number,
                    "message": (
                        f"Scored leaf {item_number} has no usable answer or "
                        "solution evidence."
                    ),
                    "suggestions": [{
                        "source_question_id": evidence.get("source_question_id") or item_number,
                        "source_block_index": evidence.get("source_block_index"),
                        "source_page": evidence.get("source_page"),
                        "source_character_offset": evidence.get("source_character_offset"),
                        "rejected_content_roles": evidence.get("rejected_content_roles") or [],
                        "rejected_question_prompt": bool(prompt),
                        "visual_evidence_present": bool(evidence.get("visual_evidence_present")),
                        "usable_visual_evidence_present": bool(evidence.get("usable_visual_evidence_present")),
                        "reason": "solution_evidence_missing",
                    }],
                })
            if not children and computed == 0 and not has_solution_evidence:
                unplaced_working = _unplaced_visual_working(item)
                if unplaced_working:
                    issues.append({
                        "level": "amber",
                        "category": "visual_evidence_uncertain",
                        "affected_id": item_number,
                        "message": f"Review whether the handwritten calculations for {item_number} belong in the solution.",
                        "suggestions": unplaced_working,
                    })

            alt_marks = [
                int(alt.get("marks_computed") or 0)
                for alt in alternatives
                if alt.get("label") != "NOTE_ONLY"
            ]
            if len(set(alt_marks)) > 1:
                issues.append({
                    "level": "amber",
                    "category": "alternative_mark_conflict",
                    "affected_id": item_number,
                    "message": (
                        f"Scored alternatives for {item_number} do not have "
                        "the same maximum."
                    ),
                })

            canonical_item_computed = (
                sum(int(child.get("marks", {}).get("computed") or 0) for child in children)
                if children
                else max(alt_marks or [0])
            )
            if canonical_item_computed != computed:
                issues.append({
                    "level": "red",
                    "category": "item_computed_inconsistent",
                    "affected_id": item_number,
                    "message": (
                        f"Item {item_number} stores computed marks {computed} but "
                        f"its canonical children/alternatives compute to {canonical_item_computed}."
                    ),
                })

            observed = item.get("marks", {}).get("observed")
            if observed is not None and int(observed) != computed:
                issues.append({
                    "level": "red",
                    "category": "item_total_mismatch",
                    "affected_id": item_number,
                    "message": (
                        f"Item {item_number} prints ({observed}) but canonical "
                        f"marks compute to {computed}."
                    ),
                })

            for block in item.get("context_blocks", []):
                block_id = str(block["block_id"])
                ids.append(block_id)
                validate_source_refs(block.get("source_refs"), affected_id=item_number)
                if block.get("type") == "figure":
                    asset_id = block.get("figure", {}).get("asset_id")
                    if asset_id not in asset_ids:
                        issues.append({
                            "level": "red",
                            "category": "asset_unresolved",
                            "affected_id": item_number,
                            "message": (
                                f"Figure block {block_id} references an unknown asset."
                            ),
                        })
                if block.get("type") == "math":
                    math = block.get("math") or {}
                    for field in ("source_text", "canonical_latex", "plain_text", "display_mode"):
                        if not math.get(field):
                            issues.append({
                                "level": "red",
                                "category": "math_shape_invalid",
                                "affected_id": item_number,
                                "message": f"Math block {block_id} is missing required field {field}.",
                            })
                    try:
                        validate_latex_subset(str(math.get("canonical_latex") or ""))
                    except CanonicalizationError as exc:
                        issues.append({
                            "level": "red",
                            "category": "math_parse_failed",
                            "affected_id": item_number,
                            "message": exc.public_message,
                        })

            for alt in alternatives:
                alternative_id = str(alt["alternative_id"])
                ids.append(alternative_id)
                validate_source_refs(alt.get("source_refs"), affected_id=item_number)
                alt_blocks = alt.get("blocks", [])
                alt_block_ids = {
                    str(block["block_id"])
                    for block in alt_blocks
                    if block.get("block_id")
                }

                for block in alt_blocks:
                    block_id = str(block["block_id"])
                    ids.append(block_id)
                    validate_source_refs(block.get("source_refs"), affected_id=item_number)

                    if block.get("type") == "figure":
                        figure = block.get("figure", {})
                        asset_id = figure.get("asset_id")
                        if asset_id not in asset_ids:
                            issues.append({
                                "level": "red",
                                "category": "asset_unresolved",
                                "affected_id": item_number,
                                "message": (
                                    f"Figure block {block_id} references an unknown asset."
                                ),
                            })
                        else:
                            asset = asset_by_id.get(str(asset_id)) or {}
                            if asset.get("preservation_method") == "source_crop" and (
                                str(asset.get("owner_question_id") or "") != item_number
                                or str(asset.get("spatial_visual_group_id") or "")
                                != str(figure.get("spatial_visual_group_id") or "")
                            ):
                                issues.append({
                                    "level": "red",
                                    "category": "essential_visual_asset_invalid",
                                    "affected_id": item_number,
                                    "message": (
                                        f"Figure block {block_id} does not match its "
                                        "source-crop owner or spatial group."
                                    ),
                                })

                    if block.get("type") == "math":
                        math = block.get("math") or {}
                        for field in ("source_text", "canonical_latex", "plain_text", "display_mode"):
                            if not math.get(field):
                                issues.append({
                                    "level": "red",
                                    "category": "math_shape_invalid",
                                    "affected_id": item_number,
                                    "message": f"Math block {block_id} is missing required field {field}.",
                                })
                        try:
                            validate_latex_subset(str(math.get("canonical_latex") or ""))
                        except CanonicalizationError as exc:
                            issues.append({
                                "level": "red",
                                "category": "math_parse_failed",
                                "affected_id": item_number,
                                "message": exc.public_message,
                            })

                mark_sum = 0
                for mark in alt.get("marking_points", []):
                    mark_id = str(mark["mark_id"])
                    ids.append(mark_id)
                    mark_sum += int(mark.get("count") or 0)
                    validate_source_refs(mark.get("source_refs"), affected_id=item_number)

                    descriptor = _collapse(mark.get("descriptor", ""))
                    if not descriptor or "✓" in descriptor:
                        issues.append({
                            "level": "red",
                            "category": "mark_descriptor_invalid",
                            "affected_id": item_number,
                            "message": f"Mark {mark_id} has an invalid descriptor.",
                        })

                    linked = mark.get("applies_to_block_ids") or []
                    if not linked and not source_optional:
                        issues.append({
                            "level": "amber",
                            "category": "mark_link_missing",
                            "affected_id": item_number,
                            "message": f"Mark {mark_id} is not linked to a solution block.",
                        })
                    for block_id in linked:
                        if block_id not in alt_block_ids:
                            issues.append({
                                "level": "red",
                                "category": "mark_link_invalid",
                                "affected_id": item_number,
                                "message": (
                                    f"Mark {mark_id} references a block outside "
                                    "its alternative."
                                ),
                            })

                    proof = mark.get("marking_provenance") or mark.get("source_marking") or {}
                    expected_evidence = set(proof.get("solution_evidence_ids") or [])
                    if linked and expected_evidence:
                        actual_evidence = {
                            evidence_id
                            for block in alt.get("blocks", [])
                            if block["block_id"] in linked
                            for evidence_id in (block.get("visual_evidence_ids") or
                                                (block.get("figure") or {}).get("visual_evidence_ids") or [])
                        }
                        if not expected_evidence <= actual_evidence:
                            issues.append({
                                "level": "amber",
                                "category": "mark_evidence_incomplete",
                                "affected_id": item_number,
                                "message": "Part of the working supporting this award is missing. Check the linked source evidence.",
                            })

                    ca = mark.get("consistent_accuracy") or {}
                    enabled = bool(ca.get("enabled"))
                    if mark.get("type") == "consistent_accuracy" and not enabled:
                        issues.append({
                            "level": "red",
                            "category": "ca_flag_invalid",
                            "affected_id": item_number,
                            "message": f"CA mark {mark_id} is not flagged as consistent accuracy.",
                        })
                    if mark.get("type") != "consistent_accuracy" and enabled:
                        issues.append({
                            "level": "red",
                            "category": "ca_flag_invalid",
                            "affected_id": item_number,
                            "message": f"Non-CA mark {mark_id} is incorrectly flagged as consistent accuracy.",
                        })

                    for dependency in ca.get("dependency_item_ids") or []:
                        dependency = str(dependency)
                        if dependency not in item_ids:
                            issues.append({
                                "level": "red",
                                "category": "ca_dependency_unresolved",
                                "affected_id": item_number,
                                "message": (
                                    f"CA mark {mark_id} refers to unknown dependency "
                                    f"{dependency}."
                                ),
                            })
                        elif item_order[dependency] >= item_order.get(item_id, 10**9):
                            issues.append({
                                "level": "amber",
                                "category": "ca_dependency_not_earlier",
                                "affected_id": item_number,
                                "message": (
                                    f"CA dependency {dependency} is not earlier than "
                                    f"item {item_number}."
                                ),
                            })

                if int(alt.get("marks_computed") or 0) != mark_sum:
                    issues.append({
                        "level": "red",
                        "category": "alternative_total_inconsistent",
                        "affected_id": item_number,
                        "message": (
                            f"Alternative {alternative_id} stores "
                            f"{alt.get('marks_computed')} marks but its marking "
                            f"points sum to {mark_sum}."
                        ),
                    })

        subtotal = question.get("subtotal", {})
        stored_subtotal = int(subtotal.get("computed") or 0)
        computed_subtotal = sum(
            int(item.get("marks", {}).get("computed") or 0)
            for item in top_items
        )
        if stored_subtotal != computed_subtotal:
            issues.append({
                "level": "red",
                "category": "question_computed_inconsistent",
                "affected_id": question_number,
                "message": (
                    f"Question {question_number} stores subtotal {stored_subtotal} "
                    f"but its canonical items compute to {computed_subtotal}."
                ),
            })
        if subtotal.get("observed") is not None and int(subtotal["observed"]) != stored_subtotal:
            issues.append({
                "level": "red",
                "category": "question_total_mismatch",
                "affected_id": question_number,
                "message": (
                    f"Question {question_number} observed subtotal "
                    f"{subtotal['observed']} does not equal computed {stored_subtotal}."
                ),
            })

    for exception in memo.get("exceptions") or []:
        if exception.get("exception_id"):
            ids.append(str(exception["exception_id"]))
    for correction in memo.get("corrections") or []:
        if correction.get("correction_id"):
            ids.append(str(correction["correction_id"]))

    duplicates = sorted({
        value
        for value in ids
        if ids.count(value) > 1
    })
    for duplicate in duplicates:
        issues.append({
            "level": "red",
            "category": "id_not_unique",
            "affected_id": duplicate,
            "message": f"Canonical identifier {duplicate} is not unique.",
        })

    totals = memo.get("totals", {})
    stored_document_total = int(totals.get("computed") or 0)
    computed_document_total = sum(
        int(question.get("subtotal", {}).get("computed") or 0)
        for question in memo.get("questions", [])
    )
    if stored_document_total != computed_document_total:
        issues.append({
            "level": "red",
            "category": "document_computed_inconsistent",
            "affected_id": None,
            "message": (
                f"Document stores computed total {stored_document_total} but "
                f"question subtotals compute to {computed_document_total}."
            ),
        })

    expected = totals.get("expected")
    if expected is not None and int(expected) != stored_document_total:
        issues.append({
            "level": "red",
            "category": "document_total_mismatch",
            "affected_id": None,
            "message": (
                f"Document expected total {expected} does not equal computed "
                f"total {stored_document_total}."
            ),
        })

    for correction in memo.get("corrections") or []:
        if correction.get("applied"):
            confirmation = correction.get("confirmation") or {}
            confirmation_status = (
                confirmation.get("status")
                or correction.get("confirmation_status")
            )
            if confirmation_status != "confirmed":
                issues.append({
                    "level": "red",
                    "category": "correction_not_confirmed",
                    "affected_id": str(correction.get("correction_id") or ""),
                    "message": "A correction was applied before user confirmation.",
                })

    issues.extend(geometry_consistency_issues(memo))
    mathematical_consistency = check_canonical_mathematics(memo)
    issues.extend(mathematical_consistency["issues"])

    issues = _dedupe_issues(issues)
    open_red = sum(
        1
        for exception in memo.get("exceptions") or []
        if exception.get("status") == "open" and exception.get("level") == "red"
    )
    open_amber = sum(
        1
        for exception in memo.get("exceptions") or []
        if exception.get("status") == "open" and exception.get("level") == "amber"
    )
    core_passed = not issues
    handoff_ready = core_passed and open_red == 0 and open_amber == 0

    error_codes = {issue["category"] for issue in issues}
    if open_red:
        error_codes.add("NO_OPEN_RED")
    if open_amber:
        error_codes.add("NO_PENDING_REVIEW")

    return {
        "validator_version": "phase5.0",
        "passed": handoff_ready,
        "core_invariants_passed": core_passed,
        "handoff_ready": handoff_ready,
        "open_red_count": open_red,
        "open_amber_count": open_amber,
        "issue_count": len(issues),
        "red_count": sum(1 for issue in issues if issue["level"] == "red"),
        "amber_count": sum(1 for issue in issues if issue["level"] == "amber"),
        "error_codes": sorted(error_codes),
        "issues": issues,
        "mathematical_consistency": mathematical_consistency,
        "gates": {
            "ID_UNIQUE": "id_not_unique" not in error_codes,
            "REF_RESOLVES": not any(
                code in error_codes
                for code in {
                    "source_ref_unresolved",
                    "source_ref_page_invalid",
                    "asset_source_unresolved",
                }
            ),
            "NUMBER_TREE": "number_tree_invalid" not in error_codes,
            "LEAF_SOLUTION": "leaf_solution_missing" not in error_codes,
            "ALT_MAX": "alternative_mark_conflict" not in error_codes,
            "MARK_DESCRIPTOR": "mark_descriptor_invalid" not in error_codes,
            "MARK_LINK": not any(
                code in error_codes
                for code in {"mark_link_missing", "mark_link_invalid"}
            ),
            "ITEM_TOTAL": not any(
                code in error_codes
                for code in {"item_total_mismatch", "item_computed_inconsistent"}
            ),
            "QUESTION_TOTAL": not any(
                code in error_codes
                for code in {
                    "question_total_mismatch",
                    "question_computed_inconsistent",
                }
            ),
            "DOCUMENT_TOTAL": not any(
                code in error_codes
                for code in {
                    "document_total_mismatch",
                    "document_computed_inconsistent",
                }
            ),
            "CA_DEPENDENCY": not any(
                code in error_codes
                for code in {
                    "ca_flag_invalid",
                    "ca_dependency_unresolved",
                    "ca_dependency_not_earlier",
                }
            ),
            "CORRECTION_CONFIRMED": "correction_not_confirmed" not in error_codes,
            "NO_OPEN_RED": open_red == 0,
            "NO_PENDING_REVIEW": open_amber == 0,
            "MATH_PARSE": not any(
                code in error_codes
                for code in {"math_parse_failed", "math_shape_invalid"}
            ),
            "MATH_CONSISTENCY": (
                "mathematical_consistency_conflict" not in error_codes
            ),
            "ASSET_RESOLVES": not any(
                code in error_codes
                for code in {"asset_unresolved", "essential_visual_asset_invalid"}
            ),
            "ESSENTIAL_VISUAL": "essential_visual_preservation_required" not in error_codes,
        },
    }


def build_canonical_memo(
    job: dict[str, Any],
    ingestion: dict[str, Any],
    normalized: dict[str, Any],
    structure: dict[str, Any],
    semantic: dict[str, Any],
    source_bytes: bytes,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    records, page_count, assets = _source_records(normalized, source_bytes)
    record_by_block = {record["block_index"]: record for record in records}
    # Keep the first source occurrence as the canonical representative. Genuine
    # duplicate source identifiers remain review exceptions, but a later
    # occurrence must not silently replace earlier question content/provenance.
    qmap: dict[str, dict[str, Any]] = {}
    for question in structure.get("questions", []):
        qmap.setdefault(str(question["question_id"]), question)
    visual_crop_assets = _visual_crop_assets(qmap)
    existing_asset_ids = {str(asset.get("asset_id")) for asset in assets}
    assets.extend(
        asset for asset in visual_crop_assets
        if str(asset.get("asset_id")) not in existing_asset_ids
    )

    segments_by_qid: dict[str, list[dict[str, Any]]] = {qid: [] for qid in qmap}
    for record in records:
        canonical_qids = [
            qid
            for qid, qdata in qmap.items()
            if safe_source_block_index(qdata.get("source_block_index")) == record["block_index"]
        ]
        if not canonical_qids:
            continue

        # A confirmed numbering correction changes the interpreted identifier,
        # not the immutable source token. Segment the source by the original
        # printed identifier and map those segments back onto the corrected
        # canonical identifier.
        source_to_canonical: dict[str, str] = {}
        for canonical_qid in canonical_qids:
            qdata = qmap[canonical_qid]
            source_qid = str(qdata.get("source_question_id") or canonical_qid)
            if source_qid not in source_to_canonical:
                source_to_canonical[source_qid] = canonical_qid

        segmented = _qid_segments(record, list(source_to_canonical))
        for source_qid, segments in segmented.items():
            canonical_qid = source_to_canonical.get(source_qid)
            if canonical_qid is not None:
                segments_by_qid.setdefault(canonical_qid, []).extend(segments)

    issues: list[dict[str, Any]] = []
    sem_lookup = _semantic_lookup(semantic)
    majors = sorted({int(qid.split(".")[0]) for qid in qmap})

    subtotal_by_major: dict[int, int] = {}
    question_positions = [
        (source_index, str(q["question_id"]))
        for q in structure.get("questions", [])
        if (source_index := safe_source_block_index(q.get("source_block_index"))) is not None
    ]
    for subtotal in structure.get("subtotals", []):
        resolved_major = str(subtotal.get("resolved_major_question") or "").strip()
        if re.fullmatch(r"\d{1,2}", resolved_major):
            subtotal_by_major.setdefault(int(resolved_major), int(subtotal["value"]))
            continue
        explicit_owner = str(subtotal.get("after_question") or "").strip()
        if re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,3}", explicit_owner):
            subtotal_by_major.setdefault(
                int(explicit_owner.split(".")[0]), int(subtotal["value"])
            )
            continue
        block_index = int(subtotal.get("block_index", -1))
        eligible = [item for item in question_positions if item[0] <= block_index]
        if eligible:
            latest_block = max(item[0] for item in eligible)
            same_block = [qid for pos, qid in eligible if pos == latest_block]
            # Prefer the shallowest identifier on the latest source row. This
            # correctly associates a same-row major question subtotal such as Q3 [4].
            chosen = sorted(same_block, key=lambda value: (value.count("."), len(value)))[0]
            subtotal_by_major.setdefault(
                int(chosen.split(".")[0]), int(subtotal["value"])
            )

    questions: list[dict[str, Any]] = []
    for major in majors:
        items = _build_item_tree(major, qmap, segments_by_qid, record_by_block, sem_lookup, issues)
        # A scored major question such as "3" has no child path. Represent it as a
        # synthetic item while keeping the printed number unchanged.
        major_qid = str(major)
        if major_qid in qmap and not items and not qmap[major_qid].get("context_only"):
            qdata = qmap[major_qid]
            major_source_segments = segments_by_qid.get(major_qid, [])
            selected_major_segments = _content_segments(qdata, major_source_segments)
            source_branches = _split_alternative_segments(
                selected_major_segments
            )
            alt_blocks = [
                _blocks_from_segments(major_qid, "primary" if idx == 0 else f"or{idx}", branch, issues)
                for idx, branch in enumerate(source_branches)
            ]
            source_index = safe_source_block_index(qdata.get("source_block_index"))
            record = record_by_block.get(source_index, {}) if source_index is not None else {}
            mark_branches = _marking_points_for_alternatives(
                major_qid, qdata, _marking_text(qdata, record), alt_blocks, sem_lookup, issues
            )
            alternatives = []
            for idx, blocks in enumerate(alt_blocks):
                marks = mark_branches[min(idx, len(mark_branches) - 1)] if mark_branches else []
                alternatives.append({
                    "alternative_id": f"q{major}_root_{'primary' if idx == 0 else 'or' + str(idx)}",
                    "label": "PRIMARY" if idx == 0 else "OR",
                    "blocks": blocks,
                    "marking_points": marks,
                    "marks_computed": sum(m["count"] for m in marks),
                    "source_refs": blocks[0].get("source_refs", []) if blocks else [],
                })
            computed = max([a["marks_computed"] for a in alternatives] or [0])
            observed = qdata.get("printed_marks")
            item = {
                "item_id": f"q{major}_root",
                "number": major_qid,
                "context_blocks": [],
                "children": [],
                "alternatives": alternatives,
                "marks": {
                    "observed": observed,
                    "computed": computed,
                    "status": "match" if observed is not None and int(observed) == computed else ("mismatch" if observed is not None else "missing_observed"),
                },
                "source_refs": alternatives[0].get("source_refs", []) if alternatives else [],
                "confidence": {"score": 1.0, "band": "green", "rationale": "Standalone scored major question represented as a canonical leaf item."},
                "warnings": [],
            }
            evidence_summary = _source_evidence_summary(
                qdata, major_source_segments, selected_major_segments
            )
            item["solution_evidence"] = evidence_summary
            if evidence_summary.get("prompt_text"):
                item["source_prompt"] = evidence_summary["prompt_text"]
            correction_origin = _correction_origin(qdata)
            if correction_origin is not None:
                item["correction_origin"] = correction_origin
            if qdata.get("visual_evidence"):
                item.setdefault("source_prompt", qdata.get("source_preview"))
                item["visual_evidence"] = qdata.get("visual_evidence")
            items = [item]

        computed_subtotal = sum(int(item.get("marks", {}).get("computed") or 0) for item in items)
        observed_subtotal = subtotal_by_major.get(major)
        subtotal_status = "missing_observed" if observed_subtotal is None else ("match" if observed_subtotal == computed_subtotal else "mismatch")
        questions.append({
            "question_id": f"q{major}",
            "number": str(major),
            "heading": f"QUESTION {major}",
            "context_blocks": [],
            "items": items,
            "subtotal": {
                "observed": observed_subtotal,
                "computed": computed_subtotal,
                "status": subtotal_status,
            },
            "source_refs": items[0].get("source_refs", []) if items else [],
            "confidence": {"score": 1.0, "band": "green", "rationale": "Major question grouping is deterministic."},
            "warnings": [],
        })

    _attach_unassigned_media_context(questions, records, qmap, assets)
    asset_metadata = {str(asset.get("asset_id")): asset for asset in assets}
    for question in questions:
        all_question_blocks = list(question.get("context_blocks", [])) + list(
            _iter_blocks(question.get("items", []))
        )
        for block in all_question_blocks:
            if block.get("type") != "figure":
                continue
            figure = block.setdefault("figure", {})
            metadata = asset_metadata.get(str(figure.get("asset_id")), {})
            figure.setdefault("media_class", metadata.get("media_class") or "unresolved_media")
        context_blocks = question.get("context_blocks", [])
        if context_blocks:
            question["source_refs"] = context_blocks[0].get("source_refs", [])

    all_text = _all_normalized_text(normalized)
    totals_found = [
        int(value) for value in TOTAL_RE.findall(all_text)
        if 1 <= int(value) <= 999
    ]
    document_map = normalized["content"].get("document_map")
    observed_final = (
        observed_document_total(normalized) if document_map else totals_found[-1] if totals_found else None
    )
    computed_final = sum(int(q["subtotal"]["computed"] or 0) for q in questions)
    expected_final = observed_final

    source = ingestion.get("source", {})
    document_id = "memo_" + str(source.get("sha256", normalized.get("job_id", "unknown")))[:24]

    metadata_text = (document_map or {}).get("header_text") or all_text
    try:
        metadata = resolve_document_metadata(
            metadata_text,
            job.get("teacher_metadata"),
            teacher_metadata_revision=int(job.get("teacher_metadata_revision") or 0),
            require_missing_review="teacher_metadata" in job,
            filing_metadata=job.get("filing_metadata") if document_map else None,
        )
    except MetadataValidationError as exc:
        raise CanonicalizationError(
            "TEACHER_METADATA_INVALID",
            "Stored teacher document metadata is invalid and cannot be applied.",
        ) from exc

    inherited_exceptions = (
        structure.get("exceptions", []) + semantic.get("exceptions", [])
    )
    new_issues = _dedupe_issues(issues)
    if metadata["missing_fields"]:
        new_issues.append({
            "level": "amber",
            "category": "missing_document_metadata",
            "affected_id": None,
            "message": "Document details are missing and require a teacher decision.",
            "suggestions": [{"missing_fields": metadata["missing_fields"]}],
        })
    if metadata["source_conflicts"]:
        new_issues.append({
            "level": "amber",
            "category": "document_metadata_source_conflict",
            "affected_id": None,
            "message": "The source contains contradictory document metadata.",
            "suggestions": [{"conflicting_fields": sorted(metadata["source_conflicts"])}],
        })
    if metadata["filing_conflicts"]:
        new_issues.append({
            "level": "amber",
            "category": "document_metadata_source_conflict",
            "affected_id": None,
            "message": "The assessment cover and the saved filing details disagree.",
            "suggestions": [{"conflicting_fields": metadata["filing_conflicts"]}],
        })

    assessment_month = extract_assessment_month(metadata_text, metadata["effective"]["year"])
    memo: dict[str, Any] = {
        "schema_version": "1.0",
        "document_id": document_id,
        "status": "interpreted",
        "source": {
            "files": [{
                "file_id": "source_1",
                "original_filename": job.get("source_filename"),
                "mime_type": source.get("detected_mime") or job.get("source_mime"),
                "sha256": source.get("sha256"),
                "acquisition_kind": "upload",
                "page_count": page_count,
            }],
            "assets": assets,
        },
        "document_metadata": {
            "exam_type": metadata["effective"]["exam_type"],
            "year": metadata["effective"]["year"],
            **({"assessment_month": assessment_month} if assessment_month else {}),
            "subject": metadata["effective"]["subject"],
            "paper": metadata["effective"]["paper"],
            "grade_label": metadata["effective"]["grade_label"],
            "language": None,
            "exam_code": None,
            "expected_total_marks": expected_final,
            "duration_minutes": metadata["effective"]["duration_minutes"],
            "observed_page_count_text": None,
        },
        "render_profile": os.environ.get("MEMO_RENDER_PROFILE", "PBHS_GDE_INTERNAL_V1"),
        "notes": [],
        "questions": questions,
        "totals": {
            "observed": observed_final,
            "computed": computed_final,
            "expected": expected_final,
            "status": "missing_observed" if expected_final is None else ("match" if expected_final == computed_final else "mismatch"),
        },
        "exceptions": [
            _exception_record(item)
            for item in _dedupe_issues(inherited_exceptions + new_issues)
        ],
        "corrections": [],
        "audit": {
            "job_id": normalized["job_id"],
            "metadata_resolution": metadata["audit"],
            "interpreter_runs": semantic.get("interpreter_runs", []),
            "validation_runs": [],
            "decisions": [],
        },
    }

    validation = validate_canonical(memo)
    # A structurally parsed item is not a verified marking interpretation.
    for question in memo["questions"]:
        for item in _iter_items(question.get("items",[])):
            if not item.get("marking_interpretation"):continue
            checks=[c for c in validation["mathematical_consistency"]["checks"] if c.get("question_id")==item["number"]]
            if any(c["status"]=="checked_fail" for c in checks):
                item["confidence"]={"score":0.0,"band":"red","rationale":"Source working contains a mathematical contradiction."}
            elif any(c["status"]=="not_checked" for c in checks):
                item["confidence"]={"score":0.5,"band":"amber","rationale":"Some displayed mathematics remains unsupported and unchecked."}
                if (item["marking_interpretation"].get("verification") or {}).get("status") == "verified":
                    # Source-based review and the bounded numeric checker are independent.
                    # The numeric audit remains not_checked, even when no additional decision is needed.
                    continue
                qdata = qmap.get(item["number"]) or {}
                points = qdata.get("mark_points") or []
                unchecked_checks = [c for c in checks if c["status"] == "not_checked"]
                if points and all(p.get("notation") in {"teacher_scheme_confirmed", "teacher_semantic_confirmed"} for p in points):
                    # A completed, source-specific decision covers the displayed
                    # working. Keep the independent limitations in the audit.
                    reviewed = {b["math"]["canonical_latex"] for b in _iter_blocks([item])
                                if "TEACHER_MATH_SOURCE" in b.get("warnings", [])}
                    source_conclusion = bool(re.search(
                        r"(?i)\bwithhold\b.+\bconclusion\b", qdata.get("teacher_marking_text") or ""
                    ))
                    if all(
                        (c["displayed_expression"] in reviewed and c.get("reason") in {
                            "unsupported_token", "unsupported_latex", "pair_or_interval",
                        }) or (source_conclusion and re.fullmatch(
                            r"\\therefore(?:\{\})?\s*P\([A-Z]\\cap(?:\{\})?\s*[A-Z]\)\s*=\s*P\([A-Z]\)P\([A-Z]\)"
                            r"\s*\\therefore(?:\{\})?\s*[A-Z]\\text\{ and \}[A-Z]\\text\{ are independent events\}",
                            c["displayed_expression"],
                        )) for c in unchecked_checks
                    ):
                        continue
                unchecked={"level":"amber","category":"mathematical_expression_not_checked","affected_id":item["number"],
                           "message":"Some displayed source mathematics is outside the bounded checker; verify it before confirming the marking interpretation.",
                           "suggestions":[{"displayed_expression":c["displayed_expression"],"reason":c.get("reason"),"source_refs":c.get("source_refs",[])} for c in checks if c["status"]=="not_checked"]}
                memo["exceptions"].append(_exception_record(unchecked));new_issues.append(unchecked)
    if any(item.get("marking_interpretation") for question in memo["questions"] for item in _iter_items(question.get("items",[]))):
        validation=validate_canonical(memo)
    memo["audit"]["mathematical_consistency"] = {
        "checker_version": validation["mathematical_consistency"]["checker_version"],
        "counts": validation["mathematical_consistency"]["counts"],
        "checked_expression_count": validation["mathematical_consistency"]["checked_expression_count"],
        "conflict_count": validation["mathematical_consistency"]["conflict_count"],
        "limit_reached": validation["mathematical_consistency"]["limit_reached"],
    }
    validation_issue_records = _dedupe_issues(validation["issues"])
    existing_keys = {(ex["category"], tuple(ex["affected_ids"]), ex["message"]) for ex in memo["exceptions"]}
    for item in validation_issue_records:
        record = _exception_record(item)
        key = (record["category"], tuple(record["affected_ids"]), record["message"])
        if key not in existing_keys:
            memo["exceptions"].append(record)
            new_issues.append(item)
            existing_keys.add(key)

    open_red = [ex for ex in memo["exceptions"] if ex["status"] == "open" and ex["level"] == "red"]
    open_amber = [ex for ex in memo["exceptions"] if ex["status"] == "open" and ex["level"] == "amber"]
    if open_red:
        memo["status"] = "blocked"
    elif open_amber:
        memo["status"] = "needs_review"
    elif validation["passed"]:
        memo["status"] = "render_ready"
    else:
        memo["status"] = "blocked"

    memo["audit"]["validation_runs"].append({
        "validator_version": validation["validator_version"],
        "passed": validation["passed"],
        "error_codes": validation["error_codes"],
    })

    new_exceptions = _dedupe_issues(new_issues)
    return memo, validation, new_exceptions
