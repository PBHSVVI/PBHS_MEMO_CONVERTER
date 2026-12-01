from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import io
import json
import os
import re
import time
from typing import Any, Callable

from PIL import Image, ImageStat

from .ai_router import ProviderError, _post_json, configured_provider
from .math_notation import normalize_visual_math
from .visual_coordinates import OPENAI_COORDINATE_CONTRACT, json_digest, openai_crop_pixels
from .provider_fabric import (
    PRIVACY_SCHOOL_PRIVATE,
    TASK_VISUAL_INTERPRETATION,
    ProviderFabric,
    ProviderPoolExhausted,
    ProviderTaskRequest,
)


SCHEMA_VERSION = "1.0"
OWNERSHIP_ALGORITHM_VERSION = "anchored-crop-v2"
SPATIAL_PRESERVATION_VERSION = "source-crop-v1"
VISUAL_TASK_PROMPT_VERSION = "visual-evidence-v1"
EVIDENCE_KINDS = {
    "answer",
    "answer_working",
    "marking_note",
    "teacher_comment",
    "tick",
    "cross",
    "diagram_entry",
    "other_visible_annotation",
}
VISUAL_REVIEW_THRESHOLD = 0.85
VISUAL_EVIDENCE_MAX_ITEMS = 40
DEFAULT_VISUAL_PHASE_TIMEOUT_SECONDS = 900.0
DEFAULT_VISION_REQUEST_TIMEOUT_SECONDS = 45.0
DEFAULT_VISUAL_INLINE_WAIT_SECONDS = 20.0
DEFAULT_VISUAL_PROVIDER_RATE_RETRIES = 1
DEFAULT_VISUAL_PROVIDER_TRANSIENT_RETRIES = 2
NON_RETRYABLE_VISUAL_FAILURE_CODES = {
    "VISUAL_INVALID_RESPONSE",
    "VISUAL_SOURCE_UNSUPPORTED",
    "AI_PROVIDER_UNSUPPORTED",
}
VISUAL_CONTENT_FAILURE_CODES = {
    "VISUAL_SOURCE_UNREAD",
    "VISUAL_SOURCE_UNSUPPORTED",
    "VISUAL_INVALID_IMAGE",
    "AI_PROVIDER_REQUEST_REJECTED",
    "AI_PROVIDER_HTTP_ERROR",
}
QUESTION_REF_RE = re.compile(r"^\d{1,2}(?:\.\d{1,2}){0,3}$")
QUESTION_TOKEN_RE = re.compile(r"(?<!\d)(\d{1,2}(?:\.\d{1,2}){1,3})\.?(?!\d)")
WRITE_ON_RE = re.compile(r"\bWRITE[ -]?ON\s+(?:TEST|ASSESSMENT|PAPER)\b", re.I)


class VisualEvidenceError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message


class VisualProviderDeferred(RuntimeError):
    def __init__(self, code: str, message: str, diagnostics: dict[str, Any]) -> None:
        super().__init__(message)
        self.code = code
        self.public_message = message
        self.diagnostics = diagnostics


def visual_checkpoint_ownership_is_compatible(candidate: dict[str, Any]) -> bool:
    if any(
        item.get("extractor_provider") == "openai"
        and item.get("coordinate_contract") != OPENAI_COORDINATE_CONTRACT
        for item in [*(candidate.get("evidence") or []), *(candidate.get("mark_changes") or [])]
        if isinstance(item, dict)
    ):
        return False
    explicit = candidate.get("ownership_algorithm_version")
    if explicit is not None:
        return explicit == OWNERSHIP_ALGORITHM_VERSION
    items = list(candidate.get("evidence") or []) + list(candidate.get("mark_changes") or [])
    return bool(items) and all(
        isinstance(item, dict)
        and "source_page_bbox" in item
        and "owned_question_ref" in item
        and "association_status" in item
        for item in items
    )


def visual_checkpoint_is_compatible(candidate: Any, source_sha256: str | None) -> bool:
    compatible = bool(
        isinstance(candidate, dict)
        and candidate.get("schema_version") == SCHEMA_VERSION
        and candidate.get("source_sha256") == source_sha256
        and visual_checkpoint_ownership_is_compatible(candidate)
    )
    if not compatible:
        return False
    spatial_refs = {
        str(item.get("rendered_asset_ref") or "")
        for item in candidate.get("evidence") or []
        if isinstance(item, dict)
        and item.get("effective", True)
        and item.get("kind") == "diagram_entry"
    }
    if not spatial_refs:
        return True
    assets = {
        str(item.get("path") or ""): item
        for item in candidate.get("assets") or []
        if isinstance(item, dict)
    }
    return bool(
        candidate.get("spatial_preservation_version") == SPATIAL_PRESERVATION_VERSION
        and all(ref in assets for ref in spatial_refs)
    )


def visual_failure_is_retryable(code: Any) -> bool:
    return str(code or "VISUAL_PROVIDER_FAILED") not in NON_RETRYABLE_VISUAL_FAILURE_CODES


def visual_cache_is_complete(candidate: Any, source_sha256: str | None) -> bool:
    if not visual_checkpoint_is_compatible(candidate, source_sha256):
        return False
    summary = candidate.get("summary") or {}
    expected = int(summary.get("regions_rendered") or 0)
    flagged = int(summary.get("pages_flagged") or 0)
    runs = [item for item in candidate.get("runs", []) if isinstance(item, dict)]
    if expected == 0:
        return flagged == 0
    refs = {str(item.get("rendered_asset_ref")) for item in runs if item.get("rendered_asset_ref")}
    if len(refs) < expected:
        return False
    return not any(
        item.get("success") is not True and visual_failure_is_retryable(item.get("error_code"))
        for item in runs
    )


def _coloured_pixel_ratio(image_bytes: bytes) -> float:
    with Image.open(io.BytesIO(image_bytes)) as image:
        sample = image.convert("RGB")
        sample.thumbnail((700, 900))
        pixel_source = getattr(sample, "get_flattened_data", sample.getdata)
        pixels = list(pixel_source())
    if not pixels:
        return 0.0
    coloured = sum(
        1 for red, green, blue in pixels
        if max(red, green, blue) - min(red, green, blue) >= 55
        and min(red, green, blue) < 225
    )
    return coloured / len(pixels)


def _annotation_types(page: Any) -> list[str]:
    result: list[str] = []
    try:
        annotations = page.annots()
        if annotations is None:
            return result
        for annotation in annotations:
            kind = annotation.type[1] if annotation.type else "unknown"
            result.append(str(kind).lower())
    except Exception:
        pass
    return result


def screen_pdf_page(page: Any, digital_text: str) -> dict[str, Any]:
    reasons: list[str] = []
    annotations = _annotation_types(page)
    if any("ink" in kind for kind in annotations):
        reasons.append("PDF_INK_ANNOTATIONS_PRESENT")

    images = page.get_images(full=True)
    drawings = page.get_drawings()
    if images:
        reasons.append("RASTER_OVERLAY_PRESENT")
    if drawings:
        reasons.extend([
            "NON_TEXT_VECTOR_DRAWINGS_PRESENT",
            "VISUAL_CONTENT_OUTSIDE_TEXT_LAYER",
        ])
    if not digital_text.strip():
        reasons.append("IMAGE_PAGE")
    if WRITE_ON_RE.search(digital_text):
        reasons.append("WRITE_ON_DOCUMENT")

    coloured_ratio = 0.0
    try:
        import fitz

        preview = page.get_pixmap(matrix=fitz.Matrix(1.25, 1.25), alpha=False)
        coloured_ratio = _coloured_pixel_ratio(preview.tobytes("png"))
    except Exception:
        coloured_ratio = 0.0
    if coloured_ratio >= 0.00035:
        reasons.append("COLOURED_OVERLAY_PRESENT")

    reasons = list(dict.fromkeys(reasons))
    return {
        "visual_inspection_required": bool(reasons),
        "visual_inspection_reasons": reasons,
        "visual_overlay_detected": bool(
            annotations or images or drawings or coloured_ratio >= 0.00035
        ),
        "visual_evidence_source": "deterministic_pdf_screen",
        "visual_extraction_confidence": None,
        "annotation_types": annotations,
        "raster_image_count": len(images),
        "vector_drawing_count": len(drawings),
        "coloured_pixel_ratio": round(coloured_ratio, 6),
    }


def apply_document_visual_escalation(pages: list[dict[str, Any]]) -> None:
    document_write_on = any(
        "WRITE_ON_DOCUMENT" in page.get("visual_inspection_reasons", [])
        for page in pages
    )
    if not document_write_on:
        return
    for page in pages:
        if int(page.get("digital_text_length") or 0) < 30 and not page.get("image_count"):
            continue
        page["visual_inspection_required"] = True
        reasons = list(page.get("visual_inspection_reasons") or [])
        if "WRITE_ON_DOCUMENT" not in reasons:
            reasons.append("WRITE_ON_DOCUMENT")
        page["visual_inspection_reasons"] = reasons


def image_visual_screen(kind: str) -> dict[str, Any]:
    return {
        "visual_inspection_required": True,
        "visual_inspection_reasons": ["IMAGE_PAGE", "IMAGE_SOURCE"],
        "visual_overlay_detected": True,
        "visual_evidence_source": f"deterministic_{kind}_screen",
        "visual_extraction_confidence": None,
        "annotation_types": [],
        "raster_image_count": 1,
        "vector_drawing_count": 0,
        "coloured_pixel_ratio": None,
    }


def _question_regions(page: Any) -> list[dict[str, Any]]:
    anchors: list[tuple[float, str]] = []
    try:
        words = page.get_text("words") or []
    except Exception:
        words = []
    for word in words:
        if len(word) < 5:
            continue
        match = QUESTION_TOKEN_RE.fullmatch(str(word[4]).strip())
        if match:
            anchors.append((float(word[1]), match.group(1)))
    anchors = sorted(set(anchors))
    result: list[dict[str, Any]] = []
    for index, (top, question_ref) in enumerate(anchors):
        bottom = anchors[index + 1][0] if index + 1 < len(anchors) else float(page.rect.height)
        if bottom - top < 18:
            continue
        margin = 24.0
        owned_bbox = [0.0, top, float(page.rect.width), bottom]
        result.append({
            "question_refs": [question_ref],
            "bbox": [
                0.0,
                max(0.0, top - margin),
                float(page.rect.width),
                min(float(page.rect.height), bottom + margin),
            ],
            "owned_bbox": owned_bbox,
        })
    return result


def _layout_regions(normalized: dict, page: int, *, items_only: bool = True) -> list[dict]:
    blocks = normalized["content"]["document_map"]["blocks"]
    return [{
        "question_refs": [item["question_id"]],
        "bbox": item["region"],
        "owned_bbox": item["region"],
        "asset_path": item["asset_path"],
        "printed_text": item["text"],
    } for item in blocks if item["page"] == page and item.get("region")
        and (not items_only or item["role"] == "item")]


def _render_regions(source_bytes: bytes, normalized: dict[str, Any]) -> list[dict[str, Any]]:
    kind = normalized.get("content", {}).get("kind")
    flagged = [
        page for page in normalized.get("content", {}).get("pages", [])
        if page.get("visual_inspection_required")
    ]
    if not flagged:
        return []
    if kind in {"png", "jpeg"}:
        extension = "png" if kind == "png" else "jpg"
        with Image.open(io.BytesIO(source_bytes)) as image:
            width, height = image.size
        return [{
            "page": 1,
            "question_refs": [],
            "bbox": None,
            "asset_path": f"internal/visual/pages/page-0001.{extension}",
            "image_bytes": source_bytes,
            "mime_type": "image/png" if kind == "png" else "image/jpeg",
            "printed_text": flagged[0].get("effective_text", ""),
            "render_bbox": [0.0, 0.0, float(width), float(height)],
            "owned_bbox": [0.0, 0.0, float(width), float(height)],
            "page_bbox": [0.0, 0.0, float(width), float(height)],
            "pixel_width": int(width),
            "pixel_height": int(height),
            "render_scale": 1.0,
        }]

    try:
        import fitz
        document = fitz.open(stream=source_bytes, filetype="pdf")
    except Exception as exc:
        raise VisualEvidenceError(
            "VISUAL_RENDER_FAILED", "Visual source pages could not be rendered."
        ) from exc

    regions: list[dict[str, Any]] = []
    max_regions = max(1, min(40, int(os.environ.get("MEMO_VISION_MAX_REGIONS", "24"))))
    layout = normalized["content"].get("document_map")
    page_roles = {item["page"]: item["classification"] for item in (layout or {}).get("pages", [])}
    if layout:
        flagged = [page for page in flagged if page_roles.get(page["page"]) == "question"]
    try:
        planned_pages = []
        for page_meta in flagged:
            page = document.load_page(int(page_meta["page"]) - 1)
            plan = _layout_regions(normalized, page_meta["page"]) if layout else _question_regions(page)
            planned_pages.append(plan)
        extra_regions = max(0, max_regions - len(flagged))
        for page_meta, page_regions in zip(flagged, planned_pages, strict=True):
            page_number = int(page_meta["page"])
            page = document.load_page(page_number - 1)
            page_bounds = [float(value) for value in page.rect]
            extras = max(0, len(page_regions) - 1)
            page_fallback = extras > extra_regions
            if page_fallback:
                page_regions = []
            else:
                extra_regions -= extras
            if not page_regions:
                page_regions = [{"question_refs": [], "bbox": None}]
            for region_index, region in enumerate(page_regions, start=1):
                clip = fitz.Rect(region["bbox"]) if region["bbox"] else None
                pixmap = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=clip, alpha=False)
                image_bytes = pixmap.tobytes("png")
                if region["question_refs"]:
                    suffix = "-".join(region["question_refs"]).replace(".", "_")
                    asset_path = region.get("asset_path") or f"internal/visual/regions/page-{page_number:04d}-q{suffix}.png"
                else:
                    asset_path = f"internal/visual/pages/page-{page_number:04d}.png"
                regions.append({
                    "page": page_number,
                    "question_refs": region["question_refs"],
                    "bbox": region["bbox"],
                    # The clip can be absent while the raster still has a
                    # full-page transform. Page bounds do not confer ownership.
                    "render_bbox": region["bbox"] if clip is not None else page_bounds,
                    "owned_bbox": region.get("owned_bbox"),
                    "render_scale": 2.0,
                    "asset_path": asset_path,
                    "image_bytes": image_bytes,
                    "mime_type": "image/png",
                    "printed_text": region.get("printed_text", page_meta.get("digital_text", "")),
                    "page_fallback_for_region_budget": page_fallback,
                    "region_index": region_index,
                    "page_bbox": page_bounds,
                    "pixel_width": int(pixmap.width),
                    "pixel_height": int(pixmap.height),
                })
    finally:
        document.close()
    return regions


def visual_system_prompt() -> str:
    return """You are an evidence transcriber for a mathematics marking memo.
Return ONLY additional visible handwritten, digital-ink, diagram, tick, cross,
teacher-note, or mark-change evidence from the supplied image.

DO NOT solve a missing answer. DO NOT infer an answer merely because the printed
question is visible. DO NOT invent marking allocations.
DO NOT reproduce printed question text as handwritten evidence.
Printed allocations such as (2) and printed subtotals such as [7] are already
represented by the digital text layer. Do not return them as new evidence. If
handwriting visibly changes a printed mark, return only a mark_changes item.
DO NOT assume a tick means an unseen mark
criterion. DO NOT silently repair unclear handwriting. Preserve decimal commas and
visible fraction meaning. For normalized_math, output mathematical notation rather
than prose descriptions of symbols. Never use the command \\backslash merely to
describe a visible slash. Use only common closed notation such as \\frac, \\sqrt,
\\times, \\cdot, \\leq, \\geq, \\neq, \\pm, \\in, \\notin, \\cup, \\cap, and
\\setminus when the visible meaning is unambiguous. Raw transcription must retain
what is actually visible. If notation is uncertain, set normalized_math to null,
lower confidence, and add a warning. If a symbol or association is unclear, lower
confidence and add a warning. Use only the supplied closed kinds and question anchors."""


def _vision_schema(page_number: int) -> dict[str, Any]:
    evidence_item = {
        "type": "object",
        "properties": {
            "question_ref": {"type": ["string", "null"]},
            "kind": {"type": "string", "enum": sorted(EVIDENCE_KINDS)},
            "transcription": {"type": "string"},
            "normalized_math": {"type": ["string", "null"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "source": {"type": "string", "enum": ["visual_overlay"]},
            "bbox": {
                "type": ["array", "null"],
                "items": {"type": "number"},
                "minItems": 4,
                "maxItems": 4,
            },
        },
        "required": ["question_ref", "kind", "transcription", "normalized_math", "confidence", "source", "bbox"],
        "additionalProperties": False,
    }
    mark_change = {
        "type": "object",
        "properties": {
            "question_ref": {"type": ["string", "null"]},
            "level": {"type": "string", "enum": ["item", "subtotal", "document_total"]},
            "printed_value": {"type": ["integer", "null"]},
            "visual_value": {"type": "integer", "minimum": 0, "maximum": 999},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "requires_confirmation": {"type": "boolean", "enum": [True]},
            "bbox": {"type": ["array", "null"], "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
        },
        "required": ["question_ref", "level", "printed_value", "visual_value", "confidence", "requires_confirmation", "bbox"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "schema_version": {"type": "string", "enum": [SCHEMA_VERSION]},
            "page": {"type": "integer", "enum": [page_number]},
            "visual_content_present": {"type": "boolean"},
            "evidence": {"type": "array", "items": evidence_item, "maxItems": 40},
            "mark_changes": {"type": "array", "items": mark_change, "maxItems": 20},
            "warnings": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
        },
        "required": ["schema_version", "page", "visual_content_present", "evidence", "mark_changes", "warnings"],
        "additionalProperties": False,
    }


def groq_visual_extract(
    region: dict[str, Any],
    model: str,
    *,
    deadline_monotonic: float | None = None,
    remaining_requests: int = 1,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    if configured_provider() != "groq":
        raise ProviderError("AI_PROVIDER_UNSUPPORTED", "Only approved Groq vision is supported.", retryable=False)
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        raise ProviderError(
            "AI_PROVIDER_AUTH_CONFIGURATION_FAILED",
            "The configured visual provider credential is missing.",
            retryable=False,
            category="auth_configuration",
        )
    encoded = base64.b64encode(region["image_bytes"]).decode("ascii")
    prompt = visual_system_prompt() + "\n\nKnown question anchors: " + json.dumps(region["question_refs"])
    if region.get("question_refs"):
        prompt += (
            "\nThis is an anchored crop. The named question owns the central region. "
            "The crop margins may show neighbouring questions for context; do not "
            "return their content as evidence for this crop."
        )
    prompt += "\nDigitally extracted printed text (context only):\n" + str(region["printed_text"])[:12000]
    body = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{region['mime_type']};base64,{encoded}"}},
        ]}],
        "temperature": 0,
        "max_completion_tokens": 4096,
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "memo_visual_evidence", "strict": True,
            "schema": _vision_schema(int(region["page"])),
        }},
    }
    payload, elapsed_ms = _post_json(
        "https://api.groq.com/openai/v1/chat/completions",
        {"Authorization": f"Bearer {key}"}, body,
        timeout_seconds=_bounded_env_seconds(
            "MEMO_GROQ_VISION_REQUEST_TIMEOUT_SECONDS",
            DEFAULT_VISION_REQUEST_TIMEOUT_SECONDS,
            minimum=5.0,
            maximum=75.0,
        ),
        deadline_monotonic=deadline_monotonic,
        remaining_requests=remaining_requests,
        clock=clock,
        max_rate_retries=max(
            0,
            min(3, int(os.environ.get(
                "MEMO_VISUAL_PROVIDER_RATE_RETRIES",
                str(DEFAULT_VISUAL_PROVIDER_RATE_RETRIES),
            ))),
        ),
        max_transient_retries=max(
            0,
            min(3, int(os.environ.get(
                "MEMO_VISUAL_PROVIDER_TRANSIENT_RETRIES",
                str(DEFAULT_VISUAL_PROVIDER_TRANSIENT_RETRIES),
            ))),
        ),
    )
    try:
        result = json.loads(payload["choices"][0]["message"]["content"])
    except Exception as exc:
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "The visual response was not valid structured evidence.") from exc
    result["provider"] = "groq"
    result["model"] = model
    result["elapsed_ms"] = elapsed_ms
    result["usage"] = payload.get("usage") or {}
    result["rate_limits"] = payload.get("_provider_rate_limits") or {}
    return result


def _bounded_env_seconds(
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _bounded_text(value: Any, *, maximum: int = 2000) -> str:
    if not isinstance(value, str):
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual transcription must be text.")
    return value.strip()[:maximum]


def _page_bbox(bbox: Any, region: dict[str, Any]) -> list[float] | None:
    if not isinstance(bbox, list) or len(bbox) != 4:
        return None
    render_bbox = region.get("render_bbox") or region.get("bbox")
    if not isinstance(render_bbox, list) or len(render_bbox) != 4:
        return [float(value) for value in bbox]
    if region.get("coordinate_contract") == OPENAI_COORDINATE_CONTRACT:
        width, height = region["pixel_width"], region["pixel_height"]
        return [
            float(render_bbox[0]) + float(bbox[0]) / width * (render_bbox[2] - render_bbox[0]),
            float(render_bbox[1]) + float(bbox[1]) / height * (render_bbox[3] - render_bbox[1]),
            float(render_bbox[0]) + float(bbox[2]) / width * (render_bbox[2] - render_bbox[0]),
            float(render_bbox[1]) + float(bbox[3]) / height * (render_bbox[3] - render_bbox[1]),
        ]
    scale = float(region.get("render_scale") or 1.0)
    if scale <= 0:
        scale = 1.0
    return [
        float(render_bbox[0]) + float(bbox[0]) / scale,
        float(render_bbox[1]) + float(bbox[1]) / scale,
        float(render_bbox[0]) + float(bbox[2]) / scale,
        float(render_bbox[1]) + float(bbox[3]) / scale,
    ]


def _association_status(
    question_ref: Any,
    source_page_bbox: list[float] | None,
    region: dict[str, Any],
) -> tuple[str, str | None]:
    anchors = [str(value) for value in region.get("question_refs") or []]
    owner = anchors[0] if len(anchors) == 1 else None
    if owner is None:
        if region.get("association_scope") == "labelled_question_family":
            if question_ref is None or str(question_ref) not in anchors:
                return "cross_anchor_mismatch", None
            owner = str(question_ref)
        else:
            return "unanchored", None
    if question_ref is not None and str(question_ref) != owner:
        return "cross_anchor_mismatch", owner
    owned_bbox = region.get("owned_bbox")
    if source_page_bbox is not None and isinstance(owned_bbox, list) and len(owned_bbox) == 4:
        center_x = (source_page_bbox[0] + source_page_bbox[2]) / 2
        center_y = (source_page_bbox[1] + source_page_bbox[3]) / 2
        if not (
            float(owned_bbox[0]) <= center_x <= float(owned_bbox[2])
            and float(owned_bbox[1]) <= center_y < float(owned_bbox[3])
        ):
            return "context_only", owner
    return "owned", owner


def _is_printed_numeric_rediscovery(item: dict[str, Any], region: dict[str, Any]) -> bool:
    transcription = re.sub(r"\s+", "", str(item.get("transcription") or ""))
    printed = re.sub(r"\s+", "", str(region.get("printed_text") or ""))
    if re.fullmatch(r"(?:\(\d{1,3}\)|\[\d{1,3}\])", transcription):
        return transcription in printed
    # A bare question identifier which is already one of the deterministic
    # crop anchors is printed source identity, not solution content.  Keep the
    # raw observation for audit, but do not attach it as a solution.
    return bool(
        QUESTION_REF_RE.fullmatch(transcription)
        and transcription in {
            re.sub(r"\s+", "", str(value))
            for value in region.get("question_refs") or []
        }
    )


def _bbox_iou(left: Any, right: Any) -> float:
    if not (
        isinstance(left, list) and len(left) == 4
        and isinstance(right, list) and len(right) == 4
    ):
        return 0.0
    x1, y1 = max(left[0], right[0]), max(left[1], right[1])
    x2, y2 = min(left[2], right[2]), min(left[3], right[3])
    intersection = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    left_area = max(0.0, left[2] - left[0]) * max(0.0, left[3] - left[1])
    right_area = max(0.0, right[2] - right[0]) * max(0.0, right[3] - right[1])
    union = left_area + right_area - intersection
    return intersection / union if union else 0.0


def _normalized_evidence_text(item: dict[str, Any]) -> str:
    if "level" in item and "visual_value" in item:
        return json.dumps(
            [item.get("level"), item.get("printed_value"), item.get("visual_value")],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    value = item.get("normalized_math") or item.get("transcription") or ""
    return re.sub(r"\s+", " ", str(value)).strip().lower()


def _cross_runtime_json_value(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_cross_runtime_json_value(item) for item in value]
    return value


def visual_evidence_identity_payload(item: dict[str, Any], index: int) -> dict[str, Any]:
    """Return the cross-runtime immutable legacy evidence identity payload."""
    return {
        "bbox": _cross_runtime_json_value(item.get("source_page_bbox") or item.get("bbox")),
        "index": index,
        "kind": item.get("kind"),
        "page": _cross_runtime_json_value(item.get("page")),
        "question_ref": item.get("question_ref"),
        "rendered_asset_ref": item.get("rendered_asset_ref"),
        "text": _normalized_evidence_text(item),
    }


def legacy_visual_evidence_id(item: dict[str, Any], index: int) -> str:
    canonical = json.dumps(
        visual_evidence_identity_payload(item, index),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def ensure_visual_evidence_ids(items: list[dict[str, Any]]) -> None:
    """Backfill missing historical IDs in memory; stored modern IDs are immutable."""
    for index, item in enumerate(items):
        if not item.get("evidence_id"):
            item["evidence_id"] = legacy_visual_evidence_id(item, index)


def probable_printed_identifier(item: dict[str, Any]) -> bool:
    value = re.sub(
        r"\s+", "", str(item.get("normalized_math") or item.get("transcription") or "")
    ).rstrip(".")
    return bool(QUESTION_REF_RE.fullmatch(value))


def _longest_sequential_identifier_run(items: list[dict[str, Any]]) -> int:
    grouped: dict[str, set[int]] = {}
    for item in items:
        value = re.sub(
            r"\s+", "", str(item.get("normalized_math") or item.get("transcription") or "")
        ).rstrip(".")
        parts = value.split(".")
        if len(parts) < 2 or not all(part.isdigit() for part in parts):
            continue
        grouped.setdefault(".".join(parts[:-1]), set()).add(int(parts[-1]))
    longest = 0
    for values in grouped.values():
        current = 0
        previous = None
        for value in sorted(values):
            current = current + 1 if previous is not None and value == previous + 1 else 1
            longest = max(longest, current)
            previous = value
    return longest


def classify_visual_review_unit(observations: list[dict[str, Any]]) -> dict[str, Any]:
    count = len(observations)
    distinct = {
        (str(item.get("kind") or "mark_change"), _normalized_evidence_text(item))
        for item in observations
    }
    identifier_count = sum(probable_printed_identifier(item) for item in observations)
    identifier_ratio = identifier_count / count if count else 0.0
    sequential_run = _longest_sequential_identifier_run(observations)
    cap_hit = count == VISUAL_EVIDENCE_MAX_ITEMS
    kind_count = len({str(item.get("kind") or "mark_change") for item in observations})
    runaway = bool(
        (cap_hit and (identifier_ratio >= 0.5 or sequential_run >= 5))
        or (count >= 25 and identifier_ratio >= 0.7 and sequential_run >= 5)
    )
    mixed = bool(
        not runaway
        and count >= 4
        and len(distinct) >= 3
        and (identifier_ratio >= 0.5 or kind_count >= 3)
    )
    classification = "runaway_model_output" if runaway else "mixed" if mixed else "normal"
    warnings = ["VISUAL_EVIDENCE_ITEM_CAP_REACHED"] if cap_hit else []
    return {
        "classification": classification,
        "cap_hit": cap_hit,
        "warnings": warnings,
        "probable_printed_identifier_count": identifier_count,
        "identifier_ratio": round(identifier_ratio, 4),
        "sequential_identifier_run": sequential_run,
        "distinct_observation_count": len(distinct),
    }


def distinct_visual_observations(observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in observations:
        key = (str(item.get("kind") or "mark_change"), _normalized_evidence_text(item))
        groups.setdefault(key, []).append(item)
    result = []
    for (kind, _), matches in groups.items():
        first = matches[0]
        result.append({
            "reading": str(first.get("transcription") or first.get("normalized_math") or "").strip(),
            "kind": kind,
            "evidence_ids": [str(item["evidence_id"]) for item in matches],
            "raw_observation_count": len(matches),
            "probable_printed_source_rediscovery": all(
                probable_printed_identifier(item) for item in matches
            ),
        })
    return result


def _deduplicate_visual_items(items: list[dict[str, Any]]) -> None:
    ensure_visual_evidence_ids(items)
    effective: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        item.setdefault("effective", True)
        if not item.get("effective"):
            continue
        duplicate = next((candidate for candidate in effective if (
            candidate.get("page") == item.get("page")
            and str(candidate.get("question_ref")) == str(item.get("question_ref"))
            and candidate.get("kind") == item.get("kind")
            and _normalized_evidence_text(candidate) == _normalized_evidence_text(item)
            and (
                (
                    candidate.get("source_page_bbox") is not None
                    and item.get("source_page_bbox") is not None
                )
                or candidate.get("rendered_asset_ref") == item.get("rendered_asset_ref")
            )
            and _bbox_iou(
                candidate.get("source_page_bbox") or candidate.get("bbox"),
                item.get("source_page_bbox") or item.get("bbox"),
            ) >= 0.35
        )), None)
        if duplicate is None:
            effective.append(item)
            continue
        item["effective"] = False
        item["evidence_status"] = "semantic_duplicate"
        item["duplicate_of"] = duplicate["evidence_id"]
        duplicate.setdefault("duplicate_provenance", []).append({
            "evidence_id": item["evidence_id"],
            "rendered_asset_ref": item.get("rendered_asset_ref"),
            "source_page_bbox": item.get("source_page_bbox"),
        })


def visual_association_unit_key(item: dict[str, Any]) -> tuple[str, int | None, str, str]:
    """Return the stable physical review identity for one visual observation."""
    page = item.get("page")
    try:
        page = int(page) if page is not None else None
    except (TypeError, ValueError):
        page = None
    return (
        str(item.get("rendered_asset_ref") or ""),
        page,
        str(item.get("owned_question_ref") or ""),
        str(item.get("association_status") or item.get("evidence_status") or "unresolved_question"),
    )


def visual_association_review_units(
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse raw observations into bounded physical teacher-review units.

    The raw items remain untouched in evidence.json.  Only the exception-facing
    projection is consolidated here.
    """
    groups: dict[tuple[str, int | None, str, str], list[dict[str, Any]]] = {}
    for item in items:
        groups.setdefault(visual_association_unit_key(item), []).append(item)

    units: list[dict[str, Any]] = []
    for key, observations in groups.items():
        asset, page, owned, status = key
        evidence_ids = list(dict.fromkeys(
            str(item.get("evidence_id") or "") for item in observations
            if item.get("evidence_id")
        ))
        claimed = list(dict.fromkeys(
            str(item.get("question_ref")) for item in observations
            if item.get("question_ref") is not None
        ))
        readings = list(dict.fromkeys(
            str(item.get("transcription") or item.get("normalized_math") or "").strip()
            for item in observations
            if str(item.get("transcription") or item.get("normalized_math") or "").strip()
        ))
        bboxes: list[list[float]] = []
        for item in observations:
            bbox = item.get("source_page_bbox") or item.get("bbox")
            if isinstance(bbox, list) and len(bbox) == 4 and bbox not in bboxes:
                bboxes.append([float(value) for value in bbox])
        providers = list(dict.fromkeys(
            f"{item.get('extractor_provider') or 'unknown'}:{item.get('extractor_model') or 'unknown'}"
            for item in observations
        ))
        identity = json.dumps({
            "asset": asset, "page": page, "owned": owned, "status": status,
        }, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        classification = classify_visual_review_unit(observations)
        units.append({
            "schema_version": "1.0",
            "review_unit_type": "visual_evidence_association",
            "review_unit_id": hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20],
            "rendered_asset_ref": asset,
            "page": page,
            "owned_question_ref": owned or None,
            "association_status": status,
            "claimed_question_refs": claimed,
            "transcriptions": readings,
            "evidence_ids": evidence_ids,
            "source_page_bboxes": bboxes,
            "owned_bbox": next((item.get("owned_bbox") for item in observations if item.get("owned_bbox") is not None), None),
            "raw_observation_count": len(observations),
            "provider_models": providers,
            "observation_kinds": list(dict.fromkeys(str(item.get("kind") or "mark_change") for item in observations)),
            "unit_classification": classification["classification"],
            "cap_hit": classification["cap_hit"],
            "audit_warnings": classification["warnings"],
            "probable_printed_identifier_count": classification["probable_printed_identifier_count"],
            "sequential_identifier_run": classification["sequential_identifier_run"],
            "distinct_observations": distinct_visual_observations(observations),
        })
    return units


def validate_visual_response(payload: Any, region: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual response must be an object.")
    required = {"schema_version", "page", "visual_content_present", "evidence", "mark_changes", "warnings"}
    allowed = required | {"provider", "model", "elapsed_ms", "usage", "rate_limits", "coordinate_provenance"}
    if set(payload) - allowed or not required.issubset(payload):
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual response fields do not match the closed schema.")
    if payload["schema_version"] != SCHEMA_VERSION or payload["page"] != region["page"]:
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual response identity is invalid.")
    provenance = payload.get("coordinate_provenance")
    if payload.get("provider") == "openai":
        try:
            if not isinstance(provenance, dict):
                raise ValueError("Missing declared coordinate provenance")
            envelope = {k: payload[k] for k in required | {"coordinate_provenance"}}
            width, height = provenance["pixel_width"], provenance["pixel_height"]
            dims = region.get("pixel_width"), region.get("pixel_height")
            if any(type(dimension) is not int for dimension in dims) or dims != (width, height):
                raise ValueError("Crop geometry differs from provider input")
            openai_crop_pixels(envelope, width, height)
            if any(
                not isinstance(box, list) or any(type(value) not in (int, float) for value in box)
                for box in (region.get("render_bbox"), region.get("page_bbox"))
            ):
                raise ValueError("Missing or invalid crop-to-page geometry")
            bounds = _finite_bbox(region.get("render_bbox"))
            if bounds is None:
                raise ValueError("Missing crop-to-page geometry")
            page_bounds = _finite_bbox(region.get("page_bbox"))
            if page_bounds is None or not _bbox_inside(bounds, page_bounds):
                raise ValueError("Render bounds are outside the source page")
            region = {**region, "coordinate_contract": OPENAI_COORDINATE_CONTRACT,
                      "render_bbox": bounds,
                      "pixel_width": width, "pixel_height": height}
        except (ValueError, KeyError, TypeError) as error:
            raise VisualEvidenceError("VISUAL_COORDINATES_INVALID", "The declared visual coordinate contract is invalid.") from error
    elif provenance is not None:
        raise VisualEvidenceError("VISUAL_COORDINATES_INVALID", "Coordinate provenance does not match the provider.")
    if not isinstance(payload["visual_content_present"], bool):
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual presence must be boolean.")
    if (
        not isinstance(payload["evidence"], list)
        or len(payload["evidence"]) > VISUAL_EVIDENCE_MAX_ITEMS
        or not isinstance(payload["mark_changes"], list)
        or len(payload["mark_changes"]) > 20
        or not isinstance(payload["warnings"], list)
    ):
        raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual response arrays exceed the closed schema.")
    evidence: list[dict[str, Any]] = []
    for item_index, item in enumerate(payload["evidence"]):
        if not isinstance(item, dict) or set(item) != {"question_ref", "kind", "transcription", "normalized_math", "confidence", "source", "bbox"}:
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual evidence item is invalid.")
        question_ref = item["question_ref"]
        if question_ref is not None and not QUESTION_REF_RE.fullmatch(str(question_ref)):
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual question reference is invalid.")
        if item["kind"] not in EVIDENCE_KINDS or item["source"] != "visual_overlay":
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual evidence kind or source is invalid.")
        confidence = float(item["confidence"])
        if not 0 <= confidence <= 1:
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual confidence is invalid.")
        bbox = item["bbox"]
        if bbox is not None and (not isinstance(bbox, list) or len(bbox) != 4 or not all(isinstance(v, (int, float)) for v in bbox)):
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual evidence bounding box is invalid.")
        normalized_math = item["normalized_math"]
        model_normalized_math = normalized_math
        normalization_issue = None
        if normalized_math is not None:
            model_normalized_math = _bounded_text(normalized_math)
            normalized_math, normalization_issue = normalize_visual_math(
                model_normalized_math
            )
        source_page_bbox = _page_bbox(bbox, region)
        association_status, owned_question_ref = _association_status(
            question_ref, source_page_bbox, region
        )
        if provenance is not None and bbox is None:
            association_status = "context_only"
        validated_item = {
            **item,
            "question_ref": question_ref,
            "transcription": _bounded_text(item["transcription"]),
            "normalized_math": normalized_math,
            "model_normalized_math": model_normalized_math,
            "math_normalization_issue": normalization_issue,
            "confidence": confidence,
            "page": region["page"],
            "rendered_asset_ref": region["asset_path"],
            "source_page_bbox": source_page_bbox,
            "owned_bbox": region.get("owned_bbox"),
            "render_bbox": region.get("render_bbox"),
            "page_bbox": region.get("page_bbox"),
            "owned_question_ref": owned_question_ref,
            "association_status": association_status,
            "extractor_provider": str(payload.get("provider") or "groq"),
            "extractor_model": str(payload.get("model") or "unknown"),
        }
        if provenance is not None:
            validated_item.update({
                "coordinate_contract": OPENAI_COORDINATE_CONTRACT,
                "coordinate_space": "crop_pixels", "provider_coordinate_space": "crop_unit_interval",
                "provider_bbox": provenance["provider_response"]["evidence"][item_index]["bbox"],
                "provider_response_digest": provenance["provider_response_digest"],
            })
        if association_status in {"cross_anchor_mismatch", "context_only"}:
            validated_item["effective"] = False
            validated_item["evidence_status"] = association_status
        elif _is_printed_numeric_rediscovery(validated_item, region):
            validated_item["effective"] = False
            validated_item["evidence_status"] = "printed_source_rediscovery"
        else:
            validated_item["effective"] = True
        evidence.append(validated_item)

    mark_changes: list[dict[str, Any]] = []
    for item_index, item in enumerate(payload["mark_changes"]):
        expected = {"question_ref", "level", "printed_value", "visual_value", "confidence", "requires_confirmation", "bbox"}
        if not isinstance(item, dict) or set(item) != expected or item["requires_confirmation"] is not True:
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual mark change is invalid.")
        question_ref = item["question_ref"]
        if question_ref is not None and not QUESTION_REF_RE.fullmatch(str(question_ref)):
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual mark-change question reference is invalid.")
        if item["level"] not in {"item", "subtotal", "document_total"}:
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual mark-change level is invalid.")
        confidence = float(item["confidence"])
        if not 0 <= confidence <= 1:
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual mark-change confidence is invalid.")
        bbox = item["bbox"]
        if bbox is not None and (not isinstance(bbox, list) or len(bbox) != 4 or not all(isinstance(v, (int, float)) for v in bbox)):
            raise VisualEvidenceError("VISUAL_MODEL_SCHEMA_INVALID", "Visual mark-change bounding box is invalid.")
        source_page_bbox = _page_bbox(bbox, region)
        association_status, owned_question_ref = _association_status(
            question_ref, source_page_bbox, region
        )
        if provenance is not None and bbox is None:
            association_status = "context_only"
        effective = (
            association_status not in {"cross_anchor_mismatch", "context_only"}
            and item.get("printed_value") != item.get("visual_value")
        )
        mark_changes.append({
            **item,
            "confidence": confidence,
            "page": region["page"],
            "rendered_asset_ref": region["asset_path"],
            "source_page_bbox": source_page_bbox,
            "owned_bbox": region.get("owned_bbox"),
            "owned_question_ref": owned_question_ref,
            "association_status": association_status,
            "effective": effective,
            "evidence_status": (
                association_status
                if association_status in {"cross_anchor_mismatch", "context_only"}
                else ("printed_source_rediscovery" if not effective else "mark_change")
            ),
            "extractor_provider": str(payload.get("provider") or "groq"),
            "extractor_model": str(payload.get("model") or "unknown"),
        })
        if provenance is not None:
            mark_changes[-1].update({
                "coordinate_contract": OPENAI_COORDINATE_CONTRACT,
                "coordinate_space": "crop_pixels", "provider_coordinate_space": "crop_unit_interval",
                "provider_bbox": provenance["provider_response"]["mark_changes"][item_index]["bbox"],
                "provider_response_digest": provenance["provider_response_digest"],
            })
    warnings = [_bounded_text(item, maximum=300) for item in payload["warnings"] if isinstance(item, str)]
    return {**payload, "evidence": evidence, "mark_changes": mark_changes, "warnings": warnings}


def extract_visual_evidence(
    source_bytes: bytes,
    normalized: dict[str, Any],
    *,
    runner: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    provider_fabric: ProviderFabric | None = None,
    privacy_classification: str = PRIVACY_SCHOOL_PRIVATE,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    checkpoint_callback: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    checkpoint_record: dict[str, Any] | None = None,
    required_checkpoint_regions: frozenset[str] = frozenset(),
    phase_timeout_seconds: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    phase_started = clock()
    if phase_timeout_seconds is None:
        phase_timeout_seconds = _bounded_env_seconds(
            "MEMO_VISUAL_PHASE_TIMEOUT_SECONDS",
            DEFAULT_VISUAL_PHASE_TIMEOUT_SECONDS,
            minimum=30.0,
            maximum=1800.0,
        )
    screened_pages = normalized.get("content", {}).get("pages", [])
    flagged_pages = [page for page in screened_pages if page.get("visual_inspection_required")]
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ownership_algorithm_version": OWNERSHIP_ALGORITHM_VERSION,
        "spatial_preservation_version": SPATIAL_PRESERVATION_VERSION,
        "phase": "phase2_visual_evidence",
        "job_id": normalized.get("job_id"),
        "source_sha256": normalized.get("source", {}).get("sha256"),
        "evidence": [],
        "mark_changes": [],
        "assets": [],
        "warnings": [],
        "runs": [],
        "provider_attempts": [],
        "composite_checkpoints": [],
        "retry_history": [],
        "provider_state": {
            "status": "ready",
            "circuits": [],
        },
        "summary": {
            "pages_screened": len(screened_pages),
            "pages_flagged": len(flagged_pages),
            "regions_rendered": 0,
            "vision_calls": 0,
            "image_count": 0,
            "success_count": 0,
            "failure_count": 0,
            "visual_content_count": 0,
            "partial_checkpoint_reuse": False,
            "reused_success_count": 0,
            "retried_region_count": 0,
            "new_success_count": 0,
            "new_failure_count": 0,
            "unprocessed_count": 0,
            "content_failure_count": 0,
            "infrastructure_deferred": False,
            "deferred_region_count": 0,
        },
    }

    if visual_checkpoint_is_compatible(checkpoint_record, record["source_sha256"]):
        successful_runs = [
            item for item in checkpoint_record.get("runs", [])
            if isinstance(item, dict)
            and item.get("success") is True
            and isinstance(item.get("rendered_asset_ref"), str)
        ]
        record["retry_history"] = list(checkpoint_record.get("retry_history") or []) + [
            item for item in checkpoint_record.get("runs", [])
            if isinstance(item, dict) and item.get("success") is not True
        ]
        record["provider_attempts"] = list(checkpoint_record.get("provider_attempts") or [])
        record["composite_checkpoints"] = [
            dict(item) for item in checkpoint_record.get("composite_checkpoints") or []
            if isinstance(item, dict)
        ]
        record["coordinate_responses"] = list(checkpoint_record.get("coordinate_responses") or [])
        record["evidence"] = list(checkpoint_record.get("evidence") or [])
        record["mark_changes"] = list(checkpoint_record.get("mark_changes") or [])
        record["assets"] = list(checkpoint_record.get("assets") or [])
        record["warnings"] = [
            item for item in checkpoint_record.get("warnings", [])
            if isinstance(item, dict) and item.get("code") == "VISUAL_MODEL_WARNING"
        ]
        record["runs"] = successful_runs
        record["summary"]["partial_checkpoint_reuse"] = bool(successful_runs)
        record["summary"]["reused_success_count"] = len(successful_runs)
        record["summary"]["success_count"] = len(successful_runs)
        record["summary"]["visual_content_count"] = int(
            (checkpoint_record.get("summary") or {}).get("visual_content_count") or 0
        )
    if not flagged_pages:
        return record, []

    model = os.environ.get("MEMO_GROQ_VISION_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
    fabric = provider_fabric or ProviderFabric(clock=clock)
    try:
        regions = _render_regions(source_bytes, normalized)
    except VisualEvidenceError as exc:
        record["warnings"].append({"code": exc.code, "message": exc.public_message})
        record["summary"]["failure_count"] += 1
        return record, []

    artifacts: list[dict[str, Any]] = []
    unique_regions: list[tuple[dict[str, Any], dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for region in regions:
        digest = hashlib.sha256(region["image_bytes"]).hexdigest()
        identity = region["asset_path"], digest
        if identity in seen:
            continue
        seen.add(identity)
        artifact = {
            "path": region["asset_path"],
            "data": region["image_bytes"],
            "content_type": region["mime_type"],
            "sha256": digest,
        }
        record["assets"].append({
            "path": region["asset_path"],
            "sha256": digest,
            "size_bytes": len(region["image_bytes"]),
            "mime_type": region["mime_type"],
            "pixel_width": int(region.get("pixel_width") or 0),
            "pixel_height": int(region.get("pixel_height") or 0),
            "page": int(region["page"]),
            "question_refs": [str(value) for value in region.get("question_refs") or []],
            "render_bbox": region.get("render_bbox"),
            "owned_bbox": region.get("owned_bbox"),
            "page_bbox": region.get("page_bbox"),
            "preservation_method": "source_crop",
        })
        artifacts.append(artifact)
        unique_regions.append((region, artifact))
        record["summary"]["regions_rendered"] += 1
        record["summary"]["image_count"] += 1

    total_regions = len(unique_regions)
    record["summary"]["page_budget_fallback_count"] = sum(
        bool(region.get("page_fallback_for_region_budget")) for region, _ in unique_regions
    )
    composite_by_crop = {
        str(item.get("crop_digest")): item
        for item in record.get("composite_checkpoints") or []
        if isinstance(item, dict) and item.get("crop_digest")
    }

    def retain_composite_checkpoint(value: Any, crop_digest: str) -> None:
        if not isinstance(value, dict):
            return
        stored = {**value, "crop_digest": crop_digest}
        composite_by_crop[crop_digest] = stored
        record["composite_checkpoints"] = list(composite_by_crop.values())

    completed_runs = {
        item["rendered_asset_ref"]: item
        for item in record["runs"]
        if item.get("success") is True
    }
    if required_checkpoint_regions:
        matching = {
            region["asset_path"] for region, artifact in unique_regions
            if completed_runs.get(region["asset_path"], {}).get("crop_digest") == artifact["sha256"]
        }
        if not required_checkpoint_regions.issubset(matching):
            raise VisualProviderDeferred(
                "OPENAI_CHECKPOINT_REUSE_REQUIRED",
                "The saved visual regions could not be matched safely. Conversion paused before interpretation.",
                {"required_count": len(required_checkpoint_regions),
                 "matched_count": len(required_checkpoint_regions & matching)},
            )
    inline_wait_limit = _bounded_env_seconds(
        "MEMO_VISUAL_MAX_INLINE_WAIT_SECONDS",
        DEFAULT_VISUAL_INLINE_WAIT_SECONDS,
        minimum=0.0,
        maximum=60.0,
    )
    region_attempt_counts: dict[str, int] = {}
    for previous in record.get("retry_history") or []:
        ref = previous.get("rendered_asset_ref") if isinstance(previous, dict) else None
        if ref:
            region_attempt_counts[str(ref)] = region_attempt_counts.get(str(ref), 0) + 1
    pending_rate_wait: float | None = None

    def defer_provider(
        *,
        code: str,
        category: str,
        index: int,
        region: dict[str, Any],
        artifact: dict[str, Any],
        retry_after_seconds: float | None,
        http_status: int | None,
        rate_limits: dict[str, Any] | None,
        provider_id: str = "provider_pool",
        circuits: list[dict[str, Any]] | None = None,
    ) -> None:
        opened_at = dt.datetime.now(dt.timezone.utc)
        bounded_retry = (
            min(max(0.0, retry_after_seconds), 3600.0)
            if retry_after_seconds is not None else None
        )
        circuit = {
            "provider": provider_id,
            "reason": code,
            "category": category,
            "opened_at": opened_at.isoformat(),
            "retry_after_seconds": bounded_retry,
            "retry_at": (
                (opened_at + dt.timedelta(seconds=bounded_retry)).isoformat()
                if bounded_retry is not None else None
            ),
            "consecutive_failure_count": 1,
        }
        record["provider_state"] = {
            "status": (
                "configuration_failed" if category == "auth_configuration"
                else "deferred"
            ),
            "circuits": circuits or [circuit],
        }
        record["runs"].append({
            "provider": provider_id,
            "model": model,
            "page": region["page"],
            "image_count": 1,
            "success": False,
            "status": "deferred",
            "error_code": code,
            "error_category": category,
            "http_status": http_status,
            "retry_after_seconds": bounded_retry,
            "rate_limits": rate_limits or {},
            "rendered_asset_ref": region["asset_path"],
            "region_id": region["asset_path"],
            "source_digest": record["source_sha256"],
            "crop_digest": artifact["sha256"],
            "interpretation_schema_version": SCHEMA_VERSION,
            "attempt": region_attempt_counts.get(region["asset_path"], 1),
        })
        unresolved = sum(
            1
            for remaining_region, _ in unique_regions[index - 1:]
            if remaining_region["asset_path"] not in completed_runs
        )
        record["summary"]["infrastructure_deferred"] = True
        record["summary"]["deferred_region_count"] = unresolved
        record["summary"]["unprocessed_count"] = unresolved
        emit_progress("deferred", index, region, error_code=code)
        if checkpoint_callback is not None:
            checkpoint_callback(record, artifact)

    def emit_progress(
        status: str,
        index: int,
        region: dict[str, Any],
        *,
        error_code: str | None = None,
    ) -> None:
        if progress_callback is None:
            return
        payload = {
            "status": status,
            "region_index": index,
            "region_count": total_regions,
            "page": int(region["page"]),
            "question_refs": [
                str(value) for value in (region.get("question_refs") or [])[:4]
            ],
        }
        if error_code:
            payload["error_code"] = error_code
        progress_callback(payload)

    def record_content_failure(
        region: dict[str, Any],
        artifact: dict[str, Any],
        index: int,
        code: str,
    ) -> None:
        record["warnings"].append({
            "code": code,
            "message": "Detected visual memo evidence could not be read reliably.",
            "page": region["page"],
            "rendered_asset_ref": region["asset_path"],
        })
        record["runs"].append({
            "provider": "groq", "model": model, "page": region["page"],
            "image_count": 1, "success": False, "status": "content_failure",
            "error_code": code, "error_category": "content_request",
            "rendered_asset_ref": region["asset_path"],
            "region_id": region["asset_path"],
            "source_digest": record["source_sha256"],
            "crop_digest": artifact["sha256"],
            "interpretation_schema_version": SCHEMA_VERSION,
            "attempt": region_attempt_counts.get(region["asset_path"], 1),
        })
        record["summary"]["failure_count"] += 1
        record["summary"]["new_failure_count"] += 1
        record["summary"]["content_failure_count"] += 1
        emit_progress("failed", index, region, error_code=code)
        if checkpoint_callback is not None:
            checkpoint_callback(record, artifact)

    for index, (region, artifact) in enumerate(unique_regions, start=1):
        completed = completed_runs.get(region["asset_path"])
        if completed and (
            not completed.get("crop_digest")
            or completed.get("crop_digest") == artifact["sha256"]
        ):
            emit_progress("checkpointed", index, region)
            continue
        if pending_rate_wait is not None:
            remaining_phase = max(0.0, phase_started + phase_timeout_seconds - clock())
            if pending_rate_wait <= inline_wait_limit and pending_rate_wait < remaining_phase:
                sleeper(pending_rate_wait)
                pending_rate_wait = None
            else:
                defer_provider(
                    code="AI_PROVIDER_RATE_LIMITED",
                    category="transient_capacity",
                    index=index,
                    region=region,
                    artifact=artifact,
                    retry_after_seconds=pending_rate_wait,
                    http_status=429,
                    rate_limits={},
                )
                break
        if clock() - phase_started >= phase_timeout_seconds:
            defer_provider(
                code="VISUAL_PHASE_BUDGET_EXCEEDED",
                category="transient_capacity",
                index=index,
                region=region,
                artifact=artifact,
                retry_after_seconds=None,
                http_status=None,
                rate_limits={},
            )
            break

        emit_progress("processing", index, region)
        record["summary"]["retried_region_count"] += 1
        region_attempt_counts[region["asset_path"]] = region_attempt_counts.get(region["asset_path"], 0) + 1
        provider_result = None
        try:
            if runner is None:
                prompt = visual_system_prompt() + "\n\nKnown question anchors: " + json.dumps(
                    region["question_refs"]
                )
                if region.get("question_refs"):
                    prompt += (
                        "\nThis is an anchored crop. The named question owns the central region. "
                        "The crop margins may show neighbouring questions for context; do not "
                        "return their content as evidence for this crop."
                    )
                prompt += (
                    "\nDigitally extracted printed text (context only):\n"
                    + str(region["printed_text"])[:12000]
                )
                provider_result = fabric.route(
                    ProviderTaskRequest(
                        task_type=TASK_VISUAL_INTERPRETATION,
                        region_id=region["asset_path"],
                        current_question_owner=(
                            str(region["question_refs"][0])
                            if len(region.get("question_refs") or []) == 1 else None
                        ),
                        source_question=(
                            str(region["question_refs"][0])
                            if region.get("question_refs") else None
                        ),
                        source_page=int(region["page"]),
                        source_digest=str(record["source_sha256"] or ""),
                        crop_digest=artifact["sha256"],
                        crop_bytes=region["image_bytes"],
                        crop_mime_type=region["mime_type"],
                        interpretation_schema_version=SCHEMA_VERSION,
                        task_prompt_version=VISUAL_TASK_PROMPT_VERSION,
                        privacy_classification=privacy_classification,
                        prompt=prompt,
                        response_schema=_vision_schema(int(region["page"])),
                        provider_checkpoint=composite_by_crop.get(artifact["sha256"]),
                    ),
                    deadline_monotonic=phase_started + phase_timeout_seconds,
                    remaining_requests=total_regions - index + 1,
                )
                raw = dict(provider_result.normalized_result)
                raw.update({
                    "provider": provider_result.provider_id,
                    "model": provider_result.model_id,
                    "elapsed_ms": provider_result.latency_ms,
                    "usage": provider_result.usage,
                    "rate_limits": provider_result.quota,
                })
                for attempt in provider_result.route_attempts:
                    safe_attempt = dict(attempt)
                    private_checkpoint = safe_attempt.pop(
                        "_private_composite_checkpoint", None
                    )
                    retain_composite_checkpoint(private_checkpoint, artifact["sha256"])
                    record["provider_attempts"].append({
                        **safe_attempt,
                        "region_id": region["asset_path"],
                        "crop_digest": artifact["sha256"],
                    })
                retain_composite_checkpoint(
                    provider_result.diagnostics.get("_private_composite_checkpoint"),
                    artifact["sha256"],
                )
                record["provider_state"] = {
                    "status": "ready",
                    "circuits": fabric.circuit_audit(),
                }
                record["summary"]["vision_calls"] += sum(
                    item.get("status") in {"success", "failed"}
                    for item in provider_result.route_attempts
                )
            elif runner is groq_visual_extract:
                record["summary"]["vision_calls"] += 1
                raw = runner(
                    region, model,
                    deadline_monotonic=phase_started + phase_timeout_seconds,
                    remaining_requests=total_regions - index + 1, clock=clock,
                )
            else:
                record["summary"]["vision_calls"] += 1
                raw = runner(region, model)
            result = validate_visual_response(raw, region)
        except (ProviderPoolExhausted, ProviderError, VisualEvidenceError, ValueError, TypeError) as exc:
            code = getattr(exc, "code", "VISUAL_PROVIDER_FAILED")
            route_attempts = list(getattr(exc, "attempts", None) or getattr(exc, "route_attempts", None) or [])
            for attempt in route_attempts:
                safe_attempt = dict(attempt)
                private_checkpoint = safe_attempt.pop(
                    "_private_composite_checkpoint", None
                )
                retain_composite_checkpoint(private_checkpoint, artifact["sha256"])
                record["provider_attempts"].append({
                    **safe_attempt,
                    "region_id": region["asset_path"],
                    "crop_digest": artifact["sha256"],
                })
            retain_composite_checkpoint(
                (getattr(exc, "diagnostics", None) or {}).get(
                    "_private_composite_checkpoint"
                ),
                artifact["sha256"],
            )
            if runner is None:
                record["summary"]["vision_calls"] += sum(
                    item.get("status") in {"success", "failed"} for item in route_attempts
                )
            category = getattr(exc, "category", None)
            if isinstance(exc, VisualEvidenceError):
                category = (
                    "content_request" if code in VISUAL_CONTENT_FAILURE_CODES
                    else "permanent_schema"
                )
            if category == "content_request":
                record_content_failure(region, artifact, index, code)
                continue
            defer_provider(
                code=code,
                category=str(category or "permanent_schema"),
                index=index,
                region=region,
                artifact=artifact,
                retry_after_seconds=getattr(exc, "retry_after_seconds", None),
                http_status=getattr(exc, "http_status", None),
                rate_limits=getattr(exc, "rate_limits", None),
                provider_id=(
                    str(route_attempts[-1].get("provider"))
                    if route_attempts else ("provider_pool" if runner is None else "groq")
                ),
                circuits=list(getattr(exc, "circuits", None) or fabric.circuit_audit()),
            )
            break
        record["evidence"].extend(result["evidence"])
        record["mark_changes"].extend(result["mark_changes"])
        record["warnings"].extend({"code": "VISUAL_MODEL_WARNING", "message": item, "page": region["page"]} for item in result["warnings"])
        if len(result["evidence"]) == VISUAL_EVIDENCE_MAX_ITEMS:
            record["warnings"].append({
                "code": "VISUAL_EVIDENCE_ITEM_CAP_REACHED",
                "message": "The visual model returned the maximum permitted evidence items for one physical crop.",
                "page": region["page"],
                "rendered_asset_ref": region["asset_path"],
                "item_count": VISUAL_EVIDENCE_MAX_ITEMS,
            })
        if result.get("coordinate_provenance") is not None:
            record.setdefault("coordinate_responses", []).append({
                "region_id": region["asset_path"], "crop_digest": artifact["sha256"],
                "provenance": result["coordinate_provenance"],
            })
        record["runs"].append({
            "provider": str(result.get("provider") or "groq"),
            "model": str(result.get("model") or model),
            "page": region["page"], "image_count": 1, "success": True,
            "rendered_asset_ref": region["asset_path"],
            "elapsed_ms": result.get("elapsed_ms"),
            "status": "success",
            "region_id": region["asset_path"],
            "source_digest": record["source_sha256"],
            "crop_digest": artifact["sha256"],
            "interpretation_schema_version": SCHEMA_VERSION,
            "result_digest": (
                provider_result.result_digest if provider_result is not None
                else hashlib.sha256(
                    json.dumps(result, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
            ),
            "attempt": region_attempt_counts[region["asset_path"]],
            "task_prompt_version": VISUAL_TASK_PROMPT_VERSION,
            "rate_limits": result.get("rate_limits") or {},
        })
        record["summary"]["success_count"] += 1
        record["summary"]["new_success_count"] += 1
        if result["visual_content_present"]:
            record["summary"]["visual_content_count"] += 1
        emit_progress("success", index, region)
        if checkpoint_callback is not None:
            checkpoint_callback(record, artifact)
        rate_limits = result.get("rate_limits") or {}
        remaining_requests = rate_limits.get("remaining_requests")
        remaining_tokens = rate_limits.get("remaining_tokens")
        request_tokens = (result.get("usage") or {}).get("total_tokens")
        capacity_exhausted = remaining_requests == 0
        if (
            isinstance(remaining_tokens, int)
            and isinstance(request_tokens, int)
            and remaining_tokens < request_tokens
        ):
            capacity_exhausted = True
        if capacity_exhausted and runner is not None:
            waits = [
                rate_limits.get("reset_requests_seconds"),
                rate_limits.get("reset_tokens_seconds"),
            ]
            waits = [float(value) for value in waits if isinstance(value, (int, float)) and value >= 0]
            pending_rate_wait = max(waits) if waits else inline_wait_limit + 1.0
    _deduplicate_visual_items(record["evidence"])
    _deduplicate_visual_items(record["mark_changes"])
    record["assets"] = list({
        str(item.get("path")): item
        for item in record.get("assets") or []
        if isinstance(item, dict) and item.get("path")
    }.values())
    record["summary"]["effective_evidence_count"] = sum(
        1 for item in record["evidence"] if item.get("effective", True)
    )
    record["summary"]["suppressed_evidence_count"] = sum(
        1 for item in record["evidence"] if not item.get("effective", True)
    )
    return record, artifacts


def _finite_bbox(value: Any) -> list[float] | None:
    if not isinstance(value, list) or len(value) != 4:
        return None
    try:
        box = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if not all(item == item and abs(item) != float("inf") for item in box):
        return None
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    return box


def _bbox_inside(inner: list[float], outer: list[float]) -> bool:
    return bool(
        outer[0] <= inner[0] < inner[2] <= outer[2]
        and outer[1] <= inner[1] < inner[3] <= outer[3]
    )


def _bbox_union(boxes: list[list[float]]) -> list[float] | None:
    if not boxes:
        return None
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def bind_scanned_pdf_evidence(
    source_bytes: bytes, normalized: dict, visual: dict,
) -> tuple[dict, list[dict]]:
    """Project saved full-page observations onto exact question occurrences.

    Coordinates and original responses keep their recognition raster identity.
    Focused crops are derived locally from the same source, with no provider use.
    """
    layout = normalized["content"].get("document_map")
    if not layout:
        return visual, []

    import fitz

    source_digest = hashlib.sha256(source_bytes).hexdigest()
    if source_digest != visual.get("source_sha256") or source_digest != normalized["source"]["sha256"]:
        raise VisualEvidenceError("VISUAL_SOURCE_MISMATCH", "Visual evidence does not match the source document.")
    record = copy.deepcopy(visual)
    assets = {asset["path"]: asset for asset in record.get("assets", [])}
    responses = {item["region_id"]: item for item in record.get("coordinate_responses", [])}
    runs = {run["rendered_asset_ref"]: run for run in record.get("runs", [])
            if run.get("success") is True and run.get("source_digest") == source_digest}
    artifacts = []
    request_roots = {}
    with fitz.open(stream=source_bytes, filetype="pdf") as document:
        for page in layout["pages"]:
            physical = page["page"]
            if page["classification"] != "question":
                continue
            source_page = document.load_page(physical - 1)
            page_bbox = list(source_page.rect)
            for region in _layout_regions(normalized, physical, items_only=False):
                ref = region["asset_path"]
                if ref in assets:
                    continue
                box = region["bbox"]
                pix = source_page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=fitz.Rect(box), alpha=False)
                data = pix.tobytes("png")
                digest = hashlib.sha256(data).hexdigest()
                assets[ref] = {
                    "path": ref, "sha256": digest, "size_bytes": len(data), "mime_type": "image/png",
                    "pixel_width": pix.width, "pixel_height": pix.height, "page": physical,
                    "question_refs": region["question_refs"], "page_bbox": page_bbox,
                    "render_bbox": box, "owned_bbox": box, "preservation_method": "source_crop",
                }
                artifacts.append({"path": ref, "data": data, "sha256": digest, "content_type": "image/png"})

            ref = f"internal/visual/pages/page-{physical:04d}.png"
            run, response, asset = runs.get(ref), responses.get(ref), assets.get(ref)
            if not (run and response and asset and asset.get("render_bbox") == page_bbox
                    and asset.get("page_bbox") == page_bbox):
                continue
            provenance = response.get("provenance") or {}
            original = provenance.get("provider_response")
            if not isinstance(original, dict) or original.get("page") != physical:
                continue
            pix = source_page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            digest = hashlib.sha256(pix.tobytes("png")).hexdigest()
            if digest != asset["sha256"] or digest != run.get("crop_digest") or digest != response.get("crop_digest"):
                continue
            try:
                replay = openai_crop_pixels(original, pix.width, pix.height)
                if replay["coordinate_provenance"] != provenance:
                    continue
                validated = validate_visual_response({**replay, "provider": "openai"}, {
                    "page": physical, "pixel_width": pix.width, "pixel_height": pix.height,
                    "render_bbox": page_bbox, "page_bbox": page_bbox, "asset_path": ref,
                })
            except (ValueError, KeyError, TypeError, VisualEvidenceError):
                continue
            request_roots[ref] = (asset, original, validated)

    region_owners: dict[int, list[dict]] = {}
    for page in layout["pages"]:
        region_owners[page["page"]] = _layout_regions(normalized, page["page"])
    bound_count = 0
    for field in ("evidence", "mark_changes"):
        for item in record.get(field, []):
            ref = item.get("recognition_asset_ref") or item.get("rendered_asset_ref")
            if ref not in request_roots or item.get("recognition_asset_ref"):
                continue
            asset, original, replay = request_roots[ref]
            if item.get("provider_response_digest") != json_digest(original):
                continue
            box = _finite_bbox(item.get("source_page_bbox"))
            if box is None or not _bbox_inside(box, asset["page_bbox"]):
                continue
            if not any(
                all(candidate.get(key) == item.get(key) for key in
                    ("question_ref", "kind", "transcription", "printed_value", "visual_value",
                     "provider_bbox", "source_page_bbox"))
                for candidate in replay[field]
            ):
                continue
            matches = [region for region in region_owners.get(asset["page"], [])
                       if _bbox_inside(box, region["owned_bbox"])]
            if len(matches) != 1:
                continue
            region = matches[0]
            qid = region["question_refs"][0]
            if item.get("question_ref") not in (None, qid):
                continue
            item.update({
                "recognition_asset_ref": ref,
                "rendered_asset_ref": region["asset_path"],
                "owned_question_ref": qid,
                "owned_bbox": region["owned_bbox"],
                "association_status": "owned",
            })
            bound_count += 1
    for item in record.get("evidence", []):
        if item.get("effective", True) and item.get("association_status") == "unanchored":
            item["effective"] = False
            item["evidence_status"] = "scan_owner_unverified"
    record["assets"] = list(assets.values())
    record["document_map_replay"] = {"full_page_responses_verified": len(request_roots),
                                     "newly_bound_observations": bound_count}
    return record, artifacts


def spatial_visual_groups(
    evidence_items: list[dict[str, Any]],
    assets: list[dict[str, Any]],
    *,
    verified_bounds_ids: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Build stable source-crop groups for position-dependent answer evidence."""
    ensure_visual_evidence_ids(evidence_items)
    asset_by_path = {
        str(asset.get("path") or ""): asset
        for asset in assets
        if isinstance(asset, dict) and asset.get("path")
    }
    grouped: dict[tuple[str, int, str], list[tuple[int, dict[str, Any]]]] = {}
    for order, item in enumerate(evidence_items):
        if not item.get("effective", True) or item.get("kind") != "diagram_entry":
            continue
        qid = str(item.get("owned_question_ref") or item.get("question_ref") or "")
        asset_ref = str(item.get("rendered_asset_ref") or "")
        try:
            page = int(item.get("page"))
        except (TypeError, ValueError):
            page = 0
        grouped.setdefault((qid, page, asset_ref), []).append((order, item))

    result: list[dict[str, Any]] = []
    for (qid, page, asset_ref), ordered_items in grouped.items():
        observations = [item for _, item in ordered_items]
        asset = asset_by_path.get(asset_ref)
        page_bbox = _finite_bbox((asset or {}).get("page_bbox"))
        crop_bbox = _finite_bbox((asset or {}).get("render_bbox"))
        owned_bbox = _finite_bbox((asset or {}).get("owned_bbox"))
        evidence_boxes = [
            box for item in observations
            if (box := _finite_bbox(item.get("source_page_bbox"))) is not None
        ]
        reasons: list[str] = []
        if not qid or page < 1 or not asset_ref:
            reasons.append("unstable_owner_identity")
        if any(
            item.get("association_status") != "owned"
            or str(item.get("owned_question_ref") or "") != qid
            for item in observations
        ):
            reasons.append("owner_association_unresolved")
        if any(float(item.get("confidence") or 0) < VISUAL_REVIEW_THRESHOLD
               and item.get("evidence_id") not in verified_bounds_ids for item in observations):
            reasons.append("evidence_confidence_below_threshold")
        if asset is None:
            reasons.append("source_crop_asset_missing")
        else:
            if str(asset.get("preservation_method") or "") != "source_crop":
                reasons.append("unsupported_asset_method")
            if (_positive_int(asset.get("size_bytes")) or 0) <= 256:
                reasons.append("source_crop_empty")
            if (
                (_positive_int(asset.get("pixel_width")) or 0) < 64
                or (_positive_int(asset.get("pixel_height")) or 0) < 64
            ):
                reasons.append("source_crop_dimensions_invalid")
            asset_owners = {str(value) for value in asset.get("question_refs") or []}
            if asset_owners != {qid}:
                reasons.append("source_crop_owner_mismatch")
            try:
                asset_page = int(asset.get("page"))
            except (TypeError, ValueError):
                asset_page = 0
            if asset_page != page:
                reasons.append("source_crop_page_mismatch")
        if page_bbox is None or crop_bbox is None or owned_bbox is None:
            reasons.append("source_crop_bounds_missing")
        elif not _bbox_inside(crop_bbox, page_bbox) or not _bbox_inside(owned_bbox, page_bbox):
            reasons.append("source_crop_bounds_invalid")
        else:
            crop_area = (crop_bbox[2] - crop_bbox[0]) * (crop_bbox[3] - crop_bbox[1])
            page_area = (page_bbox[2] - page_bbox[0]) * (page_bbox[3] - page_bbox[1])
            if page_area <= 0 or crop_area / page_area > 0.75:
                reasons.append("source_crop_excessive")
            if any(not _bbox_inside(box, owned_bbox) for box in evidence_boxes):
                reasons.append("evidence_outside_owner_bounds")
        if len(evidence_boxes) != len(observations):
            reasons.append("evidence_bounds_missing")
        if classify_visual_review_unit(observations)["classification"] == "runaway_model_output":
            reasons.append("runaway_visual_evidence")

        evidence_ids = [str(item["evidence_id"]) for item in observations]
        identity = json.dumps({
            "owner": qid,
            "page": page,
            "asset": asset_ref,
            "evidence_ids": evidence_ids,
        }, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        result.append({
            "spatial_visual_group_id": "spatial_" + digest[:20],
            "asset_id": "visual_asset_" + str((asset or {}).get("sha256") or digest)[:16],
            "owner_question_id": qid or None,
            "source_question_id": qid or None,
            "page": page or None,
            "rendered_asset_ref": asset_ref or None,
            "crop_bounds": crop_bbox,
            "owned_bbox": owned_bbox,
            "page_bbox": page_bbox,
            "evidence_bbox_union": _bbox_union(evidence_boxes),
            "visual_evidence_ids": evidence_ids,
            "evidence_order": min(order for order, _ in ordered_items),
            "spatial_semantics_required": True,
            "preservation_method": "source_crop",
            "reliable": not reasons,
            "reliability_failures": list(dict.fromkeys(reasons)),
            "asset": dict(asset) if asset is not None else None,
        })
    return result


def _context_annotation_needs_no_separate_review(
    item: dict[str, Any], owner: dict[str, Any] | None, exceptions: list[dict[str, Any]],
) -> bool:
    # Keep the raw reading in the visual artifact. Only omit a separate
    # association decision for an already non-scoring context annotation.
    if (owner is None or item.get("association_status") != "context_only"
            or item.get("evidence_status") != "context_only" or item.get("effective") is not False
            or item.get("question_ref") != item.get("owned_question_ref")
            or item.get("normalized_math") or item.get("model_normalized_math")
            or item.get("math_normalization_issue")):
        return False
    box = _finite_bbox(item.get("source_page_bbox"))
    owned = _finite_bbox(item.get("owned_bbox"))
    if box is None or owned is None or owned[1] <= (box[1] + box[3]) / 2 < owned[3]:
        return False
    reading = str(item.get("transcription") or "").strip()
    if item.get("kind") == "tick" and reading.casefold() in {"✓", "✔", "tick", "red tick"}:
        return True

    # A leading margin annotation matching the actual heading belongs with
    # the existing numbering decision. It is never a numbering correction.
    page = _finite_bbox(item.get("page_bbox"))
    heading = str(owner.get("source_heading_major") or "")
    if (item.get("kind") != "other_visible_annotation" or page is None
            or not re.fullmatch(r"\d{1,2}", heading)
            or not re.fullmatch(rf"{heading}\s*[✓✔]", reading)
            or not box[1] < owned[1] <= box[3]
            or box[2] > page[0] + (page[2] - page[0]) / 10):
        return False
    return any(
        row.get("category") == "question_parent_heading_mismatch"
        and row.get("affected_id") == item.get("owned_question_ref")
        and any(
            s.get("source_page") == item.get("page")
            and s.get("source_block_index") == owner.get("source_block_index")
            and str(s.get("heading_question_id")) == heading
            for s in row.get("suggestions") or []
        )
        for row in exceptions
    )


def fuse_visual_evidence(structure: dict[str, Any], visual: dict[str, Any]) -> dict[str, Any]:
    questions = {str(item.get("question_id")): item for item in structure.get("questions", [])}
    def target_for(qid: Any, page: Any, source_asset: Any = None) -> dict[str, Any] | None:
        matches=[q for q in structure.get("questions",[]) if str(q.get("question_id"))==str(qid)]
        exact=[q for q in matches if q.get("source_page")==page]
        anchored = [q for q in exact if source_asset and q.get("source_region_asset") == source_asset]
        if len(anchored) == 1:
            return anchored[0]
        if len(exact)==1:return exact[0]
        if len(matches)==1 and matches[0].get("source_page") is None:return matches[0]
        return None
    attached = 0
    evidence_items = visual.get("evidence", [])
    _deduplicate_visual_items(evidence_items)
    mark_changes = visual.get("mark_changes", [])
    _deduplicate_visual_items(mark_changes)
    unresolved_figures = [
        {**item, "effective": True}
        for item in evidence_items
        if item.get("kind") == "diagram_entry" and item.get("evidence_status") == "scan_owner_unverified"
    ]
    spatial_groups = spatial_visual_groups([*evidence_items, *unresolved_figures], visual.get("assets") or [])
    spatial_evidence_ids = {
        evidence_id
        for group in spatial_groups
        for evidence_id in group.get("visual_evidence_ids") or []
    }
    association_items = [
        item for item in [*evidence_items, *mark_changes]
        if item.get("evidence_status") in {"cross_anchor_mismatch", "context_only"}
    ]
    association_items.extend({**item, "association_status": "unresolved_question"}
        for item in evidence_items
        if item.get("effective", True)
        and target_for(item.get("owned_question_ref") or item.get("question_ref"),
                       item.get("page"), item.get("rendered_asset_ref")) is None
    )
    association_by_id = {
        (visual_association_unit_key(item), item["evidence_id"]): item for item in association_items
    }
    for unit in visual_association_review_units(association_items):
        owner = target_for(unit["owned_question_ref"], unit["page"])
        key = (unit["rendered_asset_ref"] or "", unit["page"], unit["owned_question_ref"] or "", unit["association_status"])
        if unit["evidence_ids"] and all(
            _context_annotation_needs_no_separate_review(
                association_by_id[key, evidence_id], owner, structure.get("exceptions", []),
            )
            for evidence_id in unit["evidence_ids"]
        ):
            continue
        structure.setdefault("exceptions", []).append({
            "level": "amber",
            "category": "visual_evidence_association_uncertain",
            "affected_id": unit.get("owned_question_ref")
                or next(iter(unit.get("claimed_question_refs") or []), None),
            "message": (
                "One physical visual source region has alternative or duplicate "
                "readings and needs a bounded question-association decision."
            ),
            "suggestions": [unit],
        })
    for group in spatial_groups:
        target = target_for(group.get("owner_question_id"), group.get("page"), group.get("rendered_asset_ref"))
        if target is not None:
            target.setdefault("essential_visual_evidence", []).append(group)
        if target is not None and group.get("reliable"):
            target.setdefault("spatial_visual_groups", []).append(group)
            continue
        structure.setdefault("exceptions", []).append({
            "level": "red",
            "category": "essential_visual_preservation_required",
            "affected_id": group.get("owner_question_id"),
            "message": (
                f"Spatial answer evidence for {group.get('owner_question_id') or '[unresolved]'} "
                "could not be preserved as a reliable source-backed figure."
            ),
            "suggestions": [{
                "source_question_id": group.get("source_question_id"),
                "source_page": group.get("page"),
                "rendered_asset_ref": group.get("rendered_asset_ref"),
                "visual_evidence_ids": group.get("visual_evidence_ids"),
                "reason": group.get("reliability_failures"),
                "association_unresolved": "owner_association_unresolved" in (
                    group.get("reliability_failures") or []
                ),
            }],
        })
    for evidence_order, item in enumerate(evidence_items):
        question_ref = item.get("question_ref") or item.get("owned_question_ref")
        target = target_for(question_ref, item.get("page"), item.get("rendered_asset_ref")) if question_ref is not None else None
        confidence = float(item.get("confidence") or 0)
        if not item.get("effective", True):
            continue
        if target is None:
            continue
        target.setdefault("visual_evidence", []).append(item)
        attached += 1
        if str(item.get("evidence_id") or "") in spatial_evidence_ids:
            # Spatial labels remain auditable in visual_evidence but never
            # degrade into a linear visual_solution_segments stream.
            continue
        normalization_issue = item.get("math_normalization_issue")
        solution_kind = item.get("kind") in {"answer", "answer_working", "diagram_entry"}
        if normalization_issue and solution_kind:
            structure.setdefault("exceptions", []).append({
                "level": "amber", "category": "visual_math_notation_uncertain",
                "affected_id": question_ref,
                "message": "Visible mathematical notation could not be normalized safely and requires teacher confirmation.",
                "suggestions": [{
                    "rendered_asset_ref": item.get("rendered_asset_ref"),
                    "page": item.get("page"),
                    "transcription": item.get("transcription"),
                    "normalization_issue": normalization_issue,
                }],
            })
            continue
        if solution_kind and confidence >= VISUAL_REVIEW_THRESHOLD:
            text = str(item.get("normalized_math") or item.get("transcription") or "").strip()
            if text:
                target.setdefault("visual_solution_segments", []).append({
                    "text": text,
                    "raw_transcription": item.get("transcription"),
                    "source_ref": {"file_id": "source_1", "page": item.get("page")},
                    "rendered_asset_ref": item.get("rendered_asset_ref"),
                    "confidence": confidence,
                    "canonical_latex": item.get("normalized_math"),
                    "evidence_order": evidence_order,
                    "interpretation_evidence_id": item.get("evidence_id"),
                })
        if confidence < VISUAL_REVIEW_THRESHOLD:
            structure.setdefault("exceptions", []).append({
                "level": "amber", "category": "visual_evidence_uncertain",
                "affected_id": question_ref,
                "message": "Handwritten or visual memo evidence requires teacher confirmation.",
                "suggestions": [{
                    "rendered_asset_ref": item.get("rendered_asset_ref"),
                    "page": item.get("page"),
                    "transcription": item.get("transcription"),
                }],
            })

    for change in mark_changes:
        if not change.get("effective", True):
            continue
        structure.setdefault("exceptions", []).append({
            "level": "amber", "category": "visual_mark_change_review",
            "affected_id": change.get("owned_question_ref") or change.get("question_ref"),
            "message": "A handwritten mark allocation differs from the printed value and requires confirmation.",
            "suggestions": [{
                "printed_value": change.get("printed_value"),
                "visual_value": change.get("visual_value"),
                "level": change.get("level"),
                "rendered_asset_ref": change.get("rendered_asset_ref"),
            }],
        })
    for warning in visual.get("warnings", []):
        if warning.get("code") in {
            "VISUAL_MODEL_WARNING", "VISUAL_EVIDENCE_ITEM_CAP_REACHED",
        }:
            continue
        structure.setdefault("exceptions", []).append({
            "level": "red", "category": "visual_evidence_unread",
            "affected_id": None,
            "message": "We found handwritten or visual memo information that could not be read reliably.",
            "suggestions": [{"rendered_asset_ref": warning.get("rendered_asset_ref"), "page": warning.get("page")}],
        })
    summary = structure.setdefault("summary", {})
    summary["visual_evidence_count"] = len(evidence_items)
    summary["visual_evidence_effective_count"] = sum(
        1 for item in evidence_items if item.get("effective", True)
    )
    summary["visual_evidence_attached_count"] = attached
    summary["visual_mark_change_observation_count"] = len(mark_changes)
    summary["visual_mark_change_count"] = sum(
        1 for change in mark_changes if change.get("effective", True)
    )
    summary["visual_review_required"] = any(
        item.get("category", "").startswith("visual_")
        for item in structure.get("exceptions", [])
    )
    summary["review_required"] = bool(structure.get("exceptions"))
    summary["amber_count"] = sum(1 for item in structure.get("exceptions", []) if item.get("level") == "amber")
    summary["red_count"] = sum(1 for item in structure.get("exceptions", []) if item.get("level") == "red")
    return structure
