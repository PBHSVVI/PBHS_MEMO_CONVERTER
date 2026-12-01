"""Source-space layout for write-on PDFs with scanned pages."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from typing import Any, Callable

_HEADING = re.compile(
    r"^QUESTION\s+(\d{1,2})(\s*\(?CONT(?:INUED|['’]?D)\)?)?\s*[.:-]?\s*(?:\[\d{1,3}\])?$",
    re.I,
)
_CHILD = re.compile(r"\d{1,2}(?:\.\d{1,2}){1,3}")
_PAGE = re.compile(r"^PAGE\s+(\d{1,3})\s+OF\s+(\d{1,3})$", re.I)
_ITEM_MARK = re.compile(r"\((\d{1,2})\)")
_SUBTOTAL = re.compile(r"\[(\d{1,3})\]")
_TOTAL = re.compile(r"^TOTAL\s*[:=-]?\s*\[?(\d{1,3})\]?\s*(?:MARKS?)?$", re.I)
_COVER = re.compile(r"^[ \t]*INSTRUCTIONS\s*:|^[ \t]*(?:FORM|GRADE)\s+\w+\s+MATHEMATICS\b", re.I | re.M)
_COVER_TOTAL = re.compile(r"\bTOTAL\s*[:=-]\s*(\d{1,3})\s+MARKS?\b", re.I)


def ocr_layout_words(tsv: str, page_box: list[float]) -> list[dict[str, Any]]:
    rows = list(csv.DictReader(io.StringIO(tsv), delimiter="\t"))
    page = next((row for row in rows if row["level"] == "1"), None)
    if page is None or int(page["width"]) <= 0 or int(page["height"]) <= 0:
        return []
    dx = (page_box[2] - page_box[0]) / int(page["width"])
    dy = (page_box[3] - page_box[1]) / int(page["height"])
    words = []
    for row in rows:
        if row["level"] != "5" or not (text := (row.get("text") or "").strip()):
            continue
        x, y, w, h = (int(row[key]) for key in ("left", "top", "width", "height"))
        if w <= 0 or h <= 0:
            continue
        words.append({"text": text, "bbox": [page_box[0] + x * dx, page_box[1] + y * dy,
                                             page_box[0] + (x + w) * dx, page_box[1] + (y + h) * dy]})
    return words


def _union(boxes: list[list[float]]) -> list[float]:
    return [min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes)]


def _lines(words: list[dict]) -> list[list[dict]]:
    """Cluster words by baseline proximity, including isolated right-margin marks."""
    result: list[list[dict]] = []
    baselines: list[float] = []
    for word in sorted(words, key=lambda w: (w["bbox"][3], w["bbox"][0])):
        bottom = word["bbox"][3]
        if baselines and abs(bottom - baselines[-1]) <= 4:
            result[-1].append(word)
        else:
            result.append([word])
            baselines.append(bottom)
    return [sorted(line, key=lambda w: w["bbox"][0]) for line in result]


def _text(line: list[dict]) -> str:
    return " ".join(word["text"] for word in line)


def _inventory(words: list[dict], bounds: list[float]) -> dict[str, Any]:
    left, top, right, bottom = bounds
    width, height = right - left, bottom - top
    lines = _lines(words)
    found = {"headers": [], "children": [], "marks": [], "totals": [], "subtotals": [], "footers": []}
    for line in lines:
        first = line[0]
        x, y, _, _ = first["bbox"]
        text = _text(line)
        if y >= top + .82 * height and (footer := _PAGE.fullmatch(text)):
            found["footers"].append((int(footer[1]), int(footer[2]), y))
            continue
        if x <= left + .30 * width and (heading := _HEADING.match(text)):
            found["headers"].append({"question_id": heading[1], "bbox": _union([w["bbox"] for w in line]),
                                     "continued": bool(heading[2]), "line": text})
        token = first["text"].rstrip(".")
        tail = line[1]["text"] if len(line) >= 2 else ""
        is_item_line = x <= left + .28 * width and _CHILD.fullmatch(token) and not re.match(r"^[=<>≤≥×÷+*/]", tail)
        if is_item_line:
            found["children"].append({"question_id": token, "bbox": first["bbox"], "line": text})
        if total := _TOTAL.fullmatch(text):
            found["totals"].append({"value": int(total[1]), "bbox": _union([w["bbox"] for w in line]), "line": text})
            continue
        for word in line:
            at_margin = word["bbox"][0] >= left + .75 * width
            separated_suffix = (is_item_line and len(line) > 2 and word is line[-1]
                                and word["bbox"][0] - line[-2]["bbox"][2] >= max(24, .05 * width))
            if (at_margin or separated_suffix) and (item := _ITEM_MARK.fullmatch(word["text"])):
                found["marks"].append({**word, "value": int(item[1])})
            if at_margin and (subtotal := _SUBTOTAL.fullmatch(word["text"])):
                found["subtotals"].append({**word, "value": int(subtotal[1])})
    return {**found, "lines": lines}


def _same_box(left: dict, right: dict) -> bool:
    return abs(left["bbox"][0] - right["bbox"][0]) <= 12 and abs(left["bbox"][1] - right["bbox"][1]) <= 9


def _merge_layout(primary: dict, alternate: dict) -> None:
    for key in ("children", "marks", "subtotals"):
        for item in alternate[key]:
            match = next((anchor for anchor in primary[key] if _same_box(item, anchor)), None)
            if match is None:
                primary[key].append(item)
            elif key == "children":
                old_id, alt_id = match["question_id"], item["question_id"]
                if alt_id.count(".") > old_id.count(".") and alt_id.replace(".", "") == old_id.replace(".", ""):
                    match.update(item)
    for key in ("footers", "headers", "totals"):
        if not primary[key]:
            primary[key] = alternate[key]
    # A grand total may appear as an isolated amount in one OCR layout.
    primary["subtotals"] = [item for item in primary["subtotals"] if not any(
        item["value"] == total["value"] and abs(item["bbox"][1] - total["bbox"][1]) <= 9
        for total in primary["totals"]
    )]


def _question_blocks(layout: dict, page: dict, bounds: list[float], footer_y: float) -> list[dict]:
    left, _, right, _ = bounds
    headings = [{**heading, "role": "continuation" if heading["continued"] else "heading"}
                for heading in layout["headers"]]
    children = sorted(layout["children"], key=lambda item: item["bbox"][1])
    marks = sorted(layout["marks"], key=lambda item: item["bbox"][1])
    boundaries = sorted([*headings, *children, *layout["subtotals"], *layout["totals"]],
                        key=lambda item: item["bbox"][1])
    blocks = []
    for index, entry in enumerate(boundaries):
        x, y, _, _ = entry["bbox"]
        bottom = min(footer_y, boundaries[index + 1]["bbox"][1] - 3 if index + 1 < len(boundaries) else footer_y)
        if y >= footer_y or bottom <= y:
            continue
        if "question_id" not in entry:
            role = "total" if entry in layout["totals"] else "subtotal"
            blocks.append({**page, "role": role, "value": entry["value"], "bbox": entry["bbox"],
                           "text": entry.get("line") or entry["text"]})
            continue
        qid = entry["question_id"]
        descends = any(other["question_id"].startswith(qid + ".") and other["bbox"][0] > x + 5
                       for other in children if other["bbox"][1] > y)
        candidates = [mark for mark in marks if y - 5 <= mark["bbox"][1] < bottom]
        aligned = [mark for mark in candidates if mark["bbox"][1] <= y + 24]
        role = entry.get("role", "context" if descends and not aligned else "item")
        allocation = (aligned or candidates)[0] if role == "item" and len(aligned or candidates) == 1 else None
        if role == "item" and allocation is None and not entry["line"].startswith(qid + " "):
            continue
        prompt = entry["line"]
        if role in {"item", "context"} and not prompt.startswith(qid + " "):
            prompt = qid + " " + re.sub(r"^\S+\s*", "", prompt)
        region = [left, max(bounds[1], y - 3), right, bottom]
        blocks.append({**page, "role": role, "question_id": qid, "bbox": entry["bbox"],
                       "region": region, "text": prompt,
                       "allocation": allocation,
                       "context_only": role != "item"})
    return blocks


def _identify_continued_headings(blocks: list[dict]) -> None:
    """Use printed order and a continuing item sequence to recognize repeated headings."""
    heading = None
    previous_item = None
    for index, block in enumerate(blocks):
        if block["role"] == "subtotal":
            previous_item = None
        if block["role"] == "item":
            previous_item = block
        if block["role"] not in {"heading", "continuation"}:
            continue
        if (block["role"] == "heading" and heading == block["question_id"] and previous_item
                and block["logical_page"] == previous_item["logical_page"] + 1):
            candidates = (item for item in blocks[index + 1:] if item["logical_page"] == block["logical_page"])
            following = next((item for item in candidates if item["role"] in {"item", "heading", "subtotal"}), None)
            if following and following["role"] == "item":
                before = previous_item["question_id"].split(".")
                after = following["question_id"].split(".")
                if (len(before) > 1 and before[0] == heading and before[:-1] == after[:-1]
                        and int(after[-1]) == int(before[-1]) + 1):
                    block["role"] = "continuation"
        if block["role"] == "heading":
            previous_item = None
        heading = block["question_id"]


def _reread_discontinuous_labels(blocks: list[dict], reread: Callable[[dict], str | None]) -> None:
    previous = None
    for block in blocks:
        if block["role"] in {"heading", "subtotal"}:
            previous = None
        if block["role"] != "item":
            continue
        printed = block["question_id"]
        parts = printed.split(".")
        if previous and previous["page"] == block["page"]:
            preceding = previous["question_id"].split(".")
            if (len(parts) == len(preceding) >= 3 and parts[0] == preceding[0]
                    and parts[:-1] != preceding[:-1] and int(parts[-1]) == int(preceding[-1]) + 1
                    and abs(block["bbox"][0] - previous["bbox"][0]) <= 12):
                verified = reread(block)
                expected = ".".join([*preceding[:-1], parts[-1]])
                if verified == expected:
                    block["initial_ocr_question_id"] = printed
                    block["question_id"] = verified
                    block["text"] = verified + block["text"][len(printed):]
        previous = block


def build_pdf_document_map(
    pages: list[dict], layouts: list[tuple[list[dict], list[dict]]],
    *, reread_label: Callable[[dict], str | None] | None = None,
) -> dict | None:
    inventories = []
    for page, (words, alternate_words) in zip(pages, layouts, strict=True):
        bounds = [0.0, 0.0, page["width_points"], page["height_points"]]
        inv = _inventory(words, bounds)
        if alternate_words:
            _merge_layout(inv, _inventory(alternate_words, bounds))
        inventories.append((page, bounds, inv))
    if not any(inv["headers"] or inv["children"] and inv["marks"] for _, _, inv in inventories):
        return None
    unique_footers = [inv["footers"][0] if len(inv["footers"]) == 1 else None for _, _, inv in inventories]
    n_pages = len(pages)
    use_printed_order = (all(footer and footer[1] == n_pages for footer in unique_footers)
                         and {footer[0] for footer in unique_footers if footer} == set(range(1, n_pages + 1)))
    page_records, blocks, header_text = [], [], []
    for (page, bounds, inventory), footer in zip(inventories, unique_footers, strict=True):
        physical = page["page"]
        logical = footer[0] if use_printed_order else physical
        footer_y = footer[2] - 4 if footer else bounds[3]
        text = page["effective_text"]
        source = {"page": physical, "logical_page": logical}
        body_lines = [_text(line) for line in inventory["lines"] if line[0]["bbox"][1] < footer_y]
        printed_cover = bool(_COVER.search(text))
        if printed_cover and not inventory["headers"]:
            classification = "cover"
            header_text.append(text)
            for line in inventory["lines"]:
                if re.match(r"^INSTRUCTIONS\b", _text(line), re.I):
                    break
                if total := _COVER_TOTAL.search(_text(line)):
                    blocks.append({**source, "role": "total", "value": int(total[1]),
                                   "bbox": _union([word["bbox"] for word in line]), "text": total[0]})
        elif not body_lines or (len(body_lines) == 1 and body_lines[0].strip().upper() == "EXTRA SPACE"):
            classification = "extra_space" if body_lines else "blank"
        else:
            classification = "question"
            blocks.extend(_question_blocks(inventory, source, bounds, footer_y))
        page_records.append({**source, "printed_page": footer[0] if footer else None,
                             "classification": classification})
    if not any(block.get("question_id") for block in blocks):
        return None
    blocks.sort(key=lambda b: (b["logical_page"], b["bbox"][1]))
    if reread_label:
        _reread_discontinuous_labels(blocks, reread_label)
    if use_printed_order:
        _identify_continued_headings(blocks)
    active_heading = None
    for block in blocks:
        if block["role"] in {"heading", "continuation"}:
            active_heading = block["question_id"]
        block["parent_heading"] = active_heading
        if block.get("region"):
            locator = f"{block['question_id']}:{block['bbox']}:{block['region']}"
            digest = hashlib.sha256(locator.encode()).hexdigest()[:16]
            block["asset_path"] = f"internal/visual/regions/page-{block['page']:04d}-source-{digest}.png"
    return {"pages": page_records, "blocks": blocks,
            "page_order": "printed" if use_printed_order else "physical", "header_text": "\n".join(header_text)}
