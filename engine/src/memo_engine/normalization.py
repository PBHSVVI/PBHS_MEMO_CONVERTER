from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

from PIL import Image

from .ingestion import IngestionError, sha256_hex
from .visual_evidence import (
    apply_document_visual_escalation,
    image_visual_screen,
    screen_pdf_page,
)


class NormalizationError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS = {"w": W_NS, "m": M_NS, "a": A_NS, "r": R_NS}

VERIFIED_CHECK_SYMBOLS = {
    ("wingdings", "F0FC"), ("wingdings", "00FC"),
    ("wingdings 2", "F050"), ("wingdings 2", "0050"),
    ("segoe ui symbol", "2713"), ("segoe ui symbol", "2714"),
}


def _symbol_record(node: ET.Element) -> dict[str, Any]:
    font = str(node.get(_attr(W_NS, "font")) or "unknown")
    char = str(node.get(_attr(W_NS, "char")) or "").upper()
    canonical = "✓" if (font.lower(), char) in VERIFIED_CHECK_SYMBOLS else None
    visible = canonical or f"⟦SYM font={font} char={char or 'unknown'}⟧"
    return {"type": "symbol", "text": visible, "font": font, "char": char, "canonical": canonical, "unresolved": canonical is None}


def _attr(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def _text_from_element(element: ET.Element) -> str:
    parts: list[str] = []
    for node in element.iter():
        if node.tag in {_attr(W_NS, "t"), _attr(M_NS, "t")}:
            parts.append(node.text or "")
        elif node.tag == _attr(W_NS, "tab"):
            parts.append("\t")
        elif node.tag in {_attr(W_NS, "br"), _attr(W_NS, "cr")}:
            parts.append("\n")
    return "".join(parts)


def _paragraph_segments(p: ET.Element) -> list[dict[str, Any]]:
    """Preserve the original inline order of ordinary text and Office Math."""
    segments: list[dict[str, Any]] = []

    def add_text(value: str) -> None:
        if not value:
            return
        if segments and segments[-1].get("type") == "text":
            segments[-1]["text"] += value
        else:
            segments.append({"type": "text", "text": value})

    def walk(node: ET.Element) -> None:
        if node.tag == _attr(M_NS, "oMath"):
            segments.append({
                "type": "math",
                "text": _text_from_element(node),
                "omml": ET.tostring(node, encoding="unicode"),
            })
            return
        if node.tag == _attr(W_NS, "t"):
            add_text(node.text or "")
            return
        if node.tag == _attr(W_NS, "sym"):
            segments.append(_symbol_record(node))
            return
        if node.tag == _attr(W_NS, "tab"):
            add_text("\t")
            return
        if node.tag in {_attr(W_NS, "br"), _attr(W_NS, "cr")}:
            add_text("\n")
            return
        for child in list(node):
            walk(child)

    for child in list(p):
        # Paragraph properties contain no visible content.
        if child.tag == _attr(W_NS, "pPr"):
            continue
        walk(child)
    return segments


def _paragraph_record(p: ET.Element) -> dict[str, Any]:
    ppr = p.find("w:pPr", NS)
    style = None
    num_id = None
    ilvl = None

    if ppr is not None:
        style_node = ppr.find("w:pStyle", NS)
        if style_node is not None:
            style = style_node.get(_attr(W_NS, "val"))

        num_pr = ppr.find("w:numPr", NS)
        if num_pr is not None:
            num_node = num_pr.find("w:numId", NS)
            level_node = num_pr.find("w:ilvl", NS)
            if num_node is not None:
                num_id = num_node.get(_attr(W_NS, "val"))
            if level_node is not None:
                ilvl = level_node.get(_attr(W_NS, "val"))

    segments = _paragraph_segments(p)
    equations = [
        {"text": item["text"], "omml": item["omml"]}
        for item in segments
        if item.get("type") == "math"
    ]

    text = "".join(str(item.get("text") or "") for item in segments)
    return {
        "type": "paragraph",
        "text": text,
        "segments": segments,
        "style": style,
        "numbering": {"num_id": num_id, "level": ilvl}
        if num_id is not None or ilvl is not None
        else None,
        "equations": equations,
        "has_math": bool(equations),
        "drawing_count": len(p.findall(".//w:drawing", NS)),
    }


def _table_record(tbl: ET.Element) -> dict[str, Any]:
    rows: list[list[dict[str, Any]]] = []
    for tr in tbl.findall("./w:tr", NS):
        row: list[dict[str, Any]] = []
        for tc in tr.findall("./w:tc", NS):
            paragraphs = [_paragraph_record(p) for p in tc.findall("./w:p", NS)]
            row.append(
                {
                    "text": "\n".join(
                        item["text"] for item in paragraphs if item["text"].strip()
                    ),
                    "paragraphs": paragraphs,
                }
            )
        rows.append(row)
    return {"type": "table", "rows": rows}


def _cell_role(cell_index: int, cell_count: int) -> str:
    if cell_count <= 1:
        return "source"
    if cell_count == 2:
        return "source" if cell_index == 0 else "marking_allocation"
    if cell_count == 3:
        return "source" if cell_index < 2 else "marking_allocation"
    if cell_index < cell_count - 2:
        return "source"
    return "marking" if cell_index == cell_count - 2 else "allocation"


def _media_type(path: str) -> str:
    suffix = path.rsplit(".", 1)[-1].lower() if "." in path else "bin"
    return {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "gif": "image/gif", "bmp": "image/bmp", "tif": "image/tiff",
        "tiff": "image/tiff", "emf": "image/emf", "wmf": "image/wmf",
    }.get(suffix, "application/octet-stream")


def _pixel_dimensions(blob: bytes) -> tuple[int | None, int | None]:
    try:
        with Image.open(io.BytesIO(blob)) as image:
            return int(image.width), int(image.height)
    except Exception:
        return None, None


def _media_class(width: int | None, height: int | None) -> str:
    if width and height and height <= 64 and width / max(height, 1) >= 4:
        return "contextual_raster"
    if width and height:
        return "substantive_figure"
    return "unresolved_media"


def _docx_media_entities(
    archive: zipfile.ZipFile,
    root: ET.Element,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    try:
        rel_root = ET.fromstring(archive.read("word/_rels/document.xml.rels"))
    except KeyError:
        rel_root = None
    rel_map = (
        {
            rel.get("Id"): rel.get("Target")
            for rel in list(rel_root)
            if rel.get("Id") and rel.get("Target")
        }
        if rel_root is not None else {}
    )
    package_media: dict[str, dict[str, Any]] = {}
    for name in sorted(archive.namelist()):
        if not name.startswith("word/media/") or name.endswith("/"):
            continue
        blob = archive.read(name)
        width, height = _pixel_dimensions(blob)
        package_media[name] = {
            "path": name,
            "size_bytes": len(blob),
            "sha256": sha256_hex(blob),
            "mime_type": _media_type(name),
            "pixel_width": width,
            "pixel_height": height,
        }

    entities: list[dict[str, Any]] = []
    body = root.find("w:body", NS)
    if body is None:
        return list(package_media.values()), entities

    unit_index = 0
    for child in list(body):
        if child.tag == _attr(W_NS, "p"):
            anchors = [(None, None, 0, "body", child)]
        elif child.tag == _attr(W_NS, "tbl"):
            anchors = []
            for row_index, row in enumerate(child.findall("./w:tr", NS)):
                cells = row.findall("./w:tc", NS)
                for cell_index, cell in enumerate(cells):
                    role = _cell_role(cell_index, len(cells))
                    for paragraph_index, paragraph in enumerate(cell.findall("./w:p", NS)):
                        anchors.append((row_index, cell_index, paragraph_index, role, paragraph))
        else:
            continue

        for row_index, cell_index, paragraph_index, role, paragraph in anchors:
            for drawing_order, blip in enumerate(paragraph.findall(f".//{{{A_NS}}}blip")):
                relationship_id = blip.get(_attr(R_NS, "embed"))
                target = rel_map.get(relationship_id)
                if not relationship_id or not target:
                    continue
                package_path = "word/" + target.lstrip("/")
                meta = package_media.get(package_path)
                if meta is None:
                    continue
                anchor = {
                    "unit_index": unit_index,
                    "row_index": row_index,
                    "cell_index": cell_index,
                    "paragraph_index": paragraph_index,
                    "drawing_order": drawing_order,
                }
                entities.append({
                    "asset_id": "asset_" + str(meta["sha256"])[:16],
                    "relationship_id": relationship_id,
                    "package_path": package_path,
                    "sha256": meta["sha256"],
                    "size_bytes": meta["size_bytes"],
                    "mime_type": meta["mime_type"],
                    "pixel_width": meta["pixel_width"],
                    "pixel_height": meta["pixel_height"],
                    "media_class": _media_class(meta["pixel_width"], meta["pixel_height"]),
                    "source_unit_index": unit_index,
                    "table_row_index": row_index,
                    "cell_index": cell_index,
                    "paragraph_index": paragraph_index,
                    "drawing_order": drawing_order,
                    "cell_role": role,
                    "source_block_index": None,
                    "raw_anchor": anchor,
                })
        unit_index += 1
    return list(package_media.values()), entities


def _assign_media_source_blocks(
    units: list[dict[str, Any]],
    entities: list[dict[str, Any]],
) -> None:
    by_row: dict[tuple[int, int | None], list[dict[str, Any]]] = {}
    for entity in entities:
        by_row.setdefault(
            (int(entity["source_unit_index"]), entity.get("table_row_index")), []
        ).append(entity)

    block_index = 0
    for unit_index, unit in enumerate(units):
        if unit.get("type") == "paragraph":
            media = by_row.get((unit_index, None), [])
            if str(unit.get("text") or "").strip() or media:
                for entity in media:
                    entity["source_block_index"] = block_index
                block_index += 1
            continue
        if unit.get("type") != "table":
            continue
        for row_index, row in enumerate(unit.get("rows", [])):
            media = by_row.get((unit_index, row_index), [])
            if any(str(cell.get("text") or "").strip() for cell in row) or media:
                for entity in media:
                    entity["source_block_index"] = block_index
                block_index += 1


def normalize_docx(data: bytes) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            document_xml = archive.read("word/document.xml")
            root = ET.fromstring(document_xml)
            media, media_entities = _docx_media_entities(archive, root)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise NormalizationError(
            "NORMALIZATION_DOCX_INVALID",
            "The DOCX package could not be read during normalisation.",
        ) from exc

    try:
        root = ET.fromstring(document_xml)
    except ET.ParseError as exc:
        raise NormalizationError(
            "NORMALIZATION_DOCX_XML_INVALID",
            "The DOCX document XML could not be parsed during normalisation.",
        ) from exc

    body = root.find("w:body", NS)
    if body is None:
        raise NormalizationError(
            "NORMALIZATION_DOCX_BODY_MISSING",
            "The DOCX document body is missing.",
        )

    units: list[dict[str, Any]] = []
    paragraph_count = 0
    table_count = 0
    equation_count = 0
    drawing_count = 0

    for child in list(body):
        if child.tag == _attr(W_NS, "p"):
            record = _paragraph_record(child)
            paragraph_count += 1
            equation_count += len(record["equations"])
            drawing_count += record["drawing_count"]
            units.append(record)
        elif child.tag == _attr(W_NS, "tbl"):
            record = _table_record(child)
            table_count += 1
            for row in record["rows"]:
                for cell in row:
                    for paragraph in cell["paragraphs"]:
                        paragraph_count += 1
                        equation_count += len(paragraph["equations"])
                        drawing_count += paragraph["drawing_count"]
            units.append(record)

    _assign_media_source_blocks(units, media_entities)

    return {
        "kind": "docx",
        "units": units,
        "summary": {
            "unit_count": len(units),
            "paragraph_count": paragraph_count,
            "table_count": table_count,
            "equation_count": equation_count,
            "drawing_count": drawing_count,
            "embedded_media_count": len(media),
        },
        "embedded_media": media,
        "media_entities": media_entities,
        "ocr": {
            "engine": None,
            "attempted": 0,
            "used": 0,
            "reason": "Digital OOXML structure available; OCR not used.",
        },
    }


def _quality_gate(text: str) -> tuple[bool, list[str]]:
    stripped = text.strip()
    reasons: list[str] = []
    if not stripped:
        reasons.append("NO_DIGITAL_TEXT")
        return True, reasons

    alnum = sum(ch.isalnum() for ch in stripped)
    replacement = stripped.count("\ufffd")
    control = sum(ord(ch) < 32 and ch not in "\n\r\t" for ch in stripped)

    if len(stripped) < 40 and alnum < 20:
        reasons.append("VERY_LOW_TEXT_VOLUME")
    if replacement / max(1, len(stripped)) > 0.02:
        reasons.append("HIGH_REPLACEMENT_CHARACTER_RATE")
    if control / max(1, len(stripped)) > 0.02:
        reasons.append("HIGH_CONTROL_CHARACTER_RATE")

    return bool(reasons), reasons


def _tesseract_version() -> str:
    exe = shutil.which("tesseract")
    if not exe:
        raise NormalizationError(
            "NORMALIZATION_OCR_ENGINE_MISSING",
            "Local OCR was required but Tesseract is not installed on the hosted runner.",
        )
    result = subprocess.run(
        [exe, "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
        timeout=15,
    )
    first = result.stdout.decode("utf-8", errors="replace").splitlines()
    return first[0].strip() if first else "tesseract"


def _ocr_image(image_bytes: bytes, *, layout_mode: int | None = None) -> str:
    exe = shutil.which("tesseract")
    if not exe:
        raise NormalizationError(
            "NORMALIZATION_OCR_ENGINE_MISSING",
            "Local OCR was required but Tesseract is not installed on the hosted runner.",
        )

    # Phone cameras commonly store pixels sideways and rely on EXIF Orientation
    # for display. Tesseract does not reliably honor that metadata when reading
    # stdin, so normalise orientation deterministically before OCR.
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(image_bytes)) as image:
            corrected = ImageOps.exif_transpose(image).convert("RGB")
            buffer = io.BytesIO()
            corrected.save(buffer, format="PNG")
            image_bytes = buffer.getvalue()
    except Exception:
        # Preserve the original deterministic OCR route if Pillow cannot decode
        # the image; downstream ambiguity remains review rather than invention.
        pass

    args = [exe, "stdin", "stdout", "-l", "eng", "--psm", str(layout_mode or 6)]
    if layout_mode is not None:
        args.append("tsv")
    result = subprocess.run(
        args,
        input=image_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        raise NormalizationError(
            "NORMALIZATION_OCR_FAILED",
            "Local OCR failed on one of the required pages.",
        )
    return result.stdout.decode("utf-8", errors="replace")


def normalize_pdf(data: bytes, ingestion: dict[str, Any], *, require_layout: bool = False) -> dict[str, Any]:
    from .pdf_layout import build_pdf_document_map, ocr_layout_words

    try:
        import fitz
    except ImportError as exc:
        raise NormalizationError(
            "NORMALIZATION_PDF_RENDERER_MISSING",
            "The PDF rendering dependency is not installed.",
        ) from exc

    try:
        document = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise NormalizationError(
            "NORMALIZATION_PDF_INVALID",
            "The PDF could not be opened during normalisation.",
        ) from exc

    ingestion_pages = {
        int(page["page"]): page.get("text", "")
        for page in ingestion.get("extraction", {}).get("pages", [])
        if isinstance(page, dict) and "page" in page
    }

    pages: list[dict[str, Any]] = []
    layouts: list[tuple[list[dict], list[dict]]] = []
    ocr_attempted = 0
    ocr_used = 0
    ocr_engine: str | None = None

    def reread_label(block: dict) -> str | None:
        page = document[block["page"] - 1]
        x0, y0, x1, y1 = block["bbox"]
        clip = fitz.Rect(x0 - 4, y0 - 4, x1 + 4, y1 + 4) & page.rect
        raster = page.get_pixmap(matrix=fitz.Matrix(6, 6), clip=clip, alpha=False).tobytes("png")
        values = []
        for mode in ("7", "13"):
            process = subprocess.run(
                [shutil.which("tesseract"), "stdin", "stdout", "-l", "eng", "--psm", mode,
                 "-c", "tessedit_char_whitelist=0123456789."],
                input=raster, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=15,
            )
            if process.returncode:
                return None
            values.append(process.stdout.decode("utf-8", errors="replace").strip())
        return values[0] if values[0] == values[1] else None

    try:
        for index in range(document.page_count):
            page = document.load_page(index)
            page_number = index + 1

            digital_text = ingestion_pages.get(page_number)
            if digital_text is None:
                digital_text = page.get_text("text") or ""

            needs_ocr, reasons = _quality_gate(digital_text)
            ocr_text = ""
            words = [{"text": word[4], "bbox": list(fitz.Rect(word[:4]) * page.rotation_matrix)}
                     for word in page.get_text("words")]
            alternate_words = []

            if needs_ocr:
                if ocr_engine is None:
                    ocr_engine = _tesseract_version()
                ocr_attempted += 1
                pix = page.get_pixmap(matrix=fitz.Matrix(2.5, 2.5), alpha=False)
                image_bytes = pix.tobytes("png")
                ocr_text = _ocr_image(image_bytes)
                if ocr_text.strip():
                    ocr_used += 1
                    page_box = list(page.rect)
                    alternate_words = ocr_layout_words(_ocr_image(image_bytes, layout_mode=6), page_box)
                    sparse = page.get_pixmap(matrix=fitz.Matrix(3.0, 3.0), alpha=False)
                    sparse_words = ocr_layout_words(_ocr_image(sparse.tobytes("png"), layout_mode=11), page_box)
                    if not words:
                        words = sparse_words
                    else:
                        alternate_words.extend(sparse_words)
            layouts.append((words, alternate_words))

            effective_text = digital_text
            effective_source = "digital"

            if not digital_text.strip() and ocr_text.strip():
                effective_text = ocr_text
                effective_source = "ocr"
            elif needs_ocr and ocr_text.strip():
                # Preserve both representations. Downstream logic should not silently
                # overwrite usable digital text with OCR guesses.
                effective_source = "digital_plus_ocr"

            pages.append(
                {
                    "page": page_number,
                    "width_points": float(page.rect.width),
                    "height_points": float(page.rect.height),
                    "image_count": len(page.get_images(full=True)),
                    "digital_text": digital_text,
                    "digital_text_length": len(digital_text),
                    "ocr_required": needs_ocr,
                    "ocr_reasons": reasons,
                    "ocr_text": ocr_text,
                    "ocr_text_length": len(ocr_text),
                    "effective_text": effective_text,
                    "effective_text_source": effective_source,
                    **screen_pdf_page(page, digital_text),
                }
            )
        document_map = build_pdf_document_map(pages, layouts, reread_label=reread_label) if ocr_attempted or require_layout else None
    finally:
        document.close()

    apply_document_visual_escalation(pages)

    return {
        "kind": "pdf",
        "pages": pages,
        **({"document_map": document_map} if document_map is not None else {}),
        "summary": {
            "page_count": len(pages),
            "ocr_required_pages": sum(1 for p in pages if p["ocr_required"]),
            "digital_pages": sum(1 for p in pages if not p["ocr_required"]),
            "visual_pages_screened": len(pages),
            "visual_pages_flagged": sum(
                1 for p in pages if p["visual_inspection_required"]
            ),
        },
        "ocr": {
            "engine": ocr_engine,
            "attempted": ocr_attempted,
            "used": ocr_used,
        },
    }


def normalize_image(kind: str, data: bytes) -> dict[str, Any]:
    engine = _tesseract_version()
    text = _ocr_image(data)
    return {
        "kind": kind,
        "pages": [
            {
                "page": 1,
                "digital_text": "",
                "digital_text_length": 0,
                "ocr_required": True,
                "ocr_reasons": ["IMAGE_SOURCE"],
                "ocr_text": text,
                "ocr_text_length": len(text),
                "effective_text": text,
                "effective_text_source": "ocr",
                **image_visual_screen(kind),
            }
        ],
        "summary": {
            "page_count": 1,
            "ocr_required_pages": 1,
            "digital_pages": 0,
            "visual_pages_screened": 1,
            "visual_pages_flagged": 1,
        },
        "ocr": {
            "engine": engine,
            "attempted": 1,
            "used": 1 if text.strip() else 0,
        },
    }


def normalize_source(
    job: dict[str, Any],
    source_bytes: bytes,
    ingestion: dict[str, Any],
    *,
    require_pdf_layout: bool = False,
) -> dict[str, Any]:
    source = ingestion["source"]
    kind = source["detected_kind"]

    actual_sha = sha256_hex(source_bytes)
    if actual_sha != source["sha256"]:
        raise NormalizationError(
            "NORMALIZATION_SOURCE_HASH_MISMATCH",
            "The source file changed between ingestion and normalisation.",
        )

    if kind == "docx":
        content = normalize_docx(source_bytes)
    elif kind == "pdf":
        content = normalize_pdf(source_bytes, ingestion, require_layout=require_pdf_layout)
    elif kind in {"png", "jpeg"}:
        content = normalize_image(kind, source_bytes)
    else:
        raise NormalizationError(
            "NORMALIZATION_UNSUPPORTED_KIND",
            "The ingested source type cannot be normalised.",
        )

    return {
        "schema_version": "1.0",
        "phase": "phase2_normalization",
        "job_id": job["id"],
        "source": {
            "sha256": source["sha256"],
            "detected_kind": kind,
            "detected_mime": source["detected_mime"],
        },
        "content": content,
    }
