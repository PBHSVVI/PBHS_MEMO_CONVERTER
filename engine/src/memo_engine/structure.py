from __future__ import annotations

import hashlib
import re
from typing import Any

QUESTION_RE = re.compile(
    r"(?m)^[ \t]*(\d{1,2}(?:\.\d{1,2}){0,2})\.?(?=\s|$|\t)"
)
JAMMED_QUESTION_RE = re.compile(
    r"(?m)^[ \t]*(\d{1,2}\.\d{1,2}\.\d{1,2})(?=[A-Za-z])"
)
QUESTION_HEADING_RE = re.compile(r"(?im)^[ \t]*QUESTION[ \t]+(\d{1,2})\b")
# A canonical span boundary is deliberately stricter than heading discovery:
# the whole line must be a heading. This prevents ordinary prose such as
# ``Question 4 illustrates ...`` from terminating an item's evidence.
MAJOR_QUESTION_BOUNDARY_RE = re.compile(
    r"(?im)^[ \t]*QUESTION[ \t]+(\d{1,2})[ \t]*[.:-]?[ \t]*"
    r"(?:\[\s*\d{1,3}\s*\])?[ \t]*(?=\r?$|\n)"
)
PAGE_LABEL_RE = re.compile(r"(?im)\bPage[ \t]+(\d{1,3})[ \t]+of[ \t]+\d{1,3}\b")
SUBTOTAL_RE = re.compile(r"\[(\d{1,3})\]")
DOCUMENT_TOTAL_RE = re.compile(r"(?i)\bTOTAL\s*[:=-]?\s*\[?\s*(\d{1,3})\b")
PAREN_NUMBER_RE = re.compile(r"\((\d{1,2})\)")
MARK_TOKEN_RE = re.compile(r"(?i)^\s*(\d+)\s*(.*)$")
CODE_RE = re.compile(r"(?i)^(S\s*[/\-]?\s*R|CA|SF|AO|M|A|F|S|R)\b")
INLINE_CODE_RE = re.compile(r"(?i)(?:^|[;|])\s*(\d+)\s*(S\s*[/\-]?\s*R|CA|SF|AO|M|A|F|S|R)\b")
CHECK_RE = re.compile(r"([✓✔☑]+)")

MARK_DESCRIPTOR_PREFIXES = (
    "isol", "square", "squar", "fac", "fact", "rej", "interval", "bracket",
    "shape", "point", "conclusion", "simpl", "formula", "deriv", "answer",
    "ans", "sub", "equation", "equns", "method", "standard", "value",
    "geometric", "arithmetic", "condition", "correct", "common", "ratio",
    "sum", "algebra", "manip", "swop", "first", "second", "use", "given",
    "statement", "reason", "m=", "c=",
)


def find_question_ids(text: str) -> list[str]:
    matches = _question_occurrences(text)
    result: list[str] = []
    seen: set[str] = set()
    for _, qid in matches:
        if qid not in seen:
            result.append(qid)
            seen.add(qid)
    return result


def _question_occurrences(text: str) -> list[tuple[int, str]]:
    """Return source-ordered question identifiers with structural evidence.

    Explicit ``QUESTION n`` headings are authoritative. Dotted child labels are
    also structurally strong. A bare integer at the start of a line is accepted
    only when it looks like a prose question label; numeric data rows and numbered
    instruction preambles are excluded.
    """
    headings = [(m.start(), m.group(1)) for m in QUESTION_HEADING_RE.finditer(text)]
    first_heading = headings[0][0] if headings else None
    instruction_start = re.search(r"(?im)^[ \t]*INSTRUCTIONS?\s*:", text)
    matches: list[tuple[int, str]] = list(headings)

    for m in QUESTION_RE.finditer(text):
        qid = m.group(1)
        if "." in qid:
            matches.append((m.start(), qid))
            continue

        line_end = text.find("\n", m.end())
        if line_end < 0:
            line_end = len(text)
        tail = text[m.end():line_end].strip()
        matched_text = text[m.start():m.end()]
        has_label_period = "." in matched_text

        # Numbered instructions before the first actual question heading are not
        # assessment question identifiers.
        if (
            first_heading is not None
            and m.start() < first_heading
            and instruction_start is not None
            and instruction_start.start() < m.start()
        ):
            continue

        # Statistics/data rows such as ``68 ; 29 ; 31 ; ...`` must never create
        # a major question merely because a number begins the line.
        if not tail or re.match(r"^[;,|=<>≤≥×÷+*/]", tail):
            continue
        if re.match(r"^[\d.,;|+\-\s]+$", tail):
            continue

        child_support = bool(
            re.search(rf"(?m)^[ \t]*{re.escape(qid)}\.\d{{1,2}}\b", text)
        )
        if has_label_period or child_support:
            matches.append((m.start(), qid))

    for m in JAMMED_QUESTION_RE.finditer(text):
        matches.append((m.start(), m.group(1)))

    matches.sort(key=lambda item: (item[0], item[1].count(".")))
    result: list[tuple[int, str]] = []
    seen: set[tuple[int, str]] = set()
    for item in matches:
        if item not in seen:
            result.append(item)
            seen.add(item)
    return result


def _source_page_at(text: str, offset: int, fallback: Any = None) -> int | None:
    labels = [
        int(match.group(1))
        for match in PAGE_LABEL_RE.finditer(text)
        if match.start() <= offset
    ]
    if labels:
        return labels[-1]
    try:
        return int(fallback) if fallback is not None else None
    except (TypeError, ValueError):
        return None


def _source_line_at(text: str, offset: int) -> str:
    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    if end < 0:
        end = len(text)
    return re.sub(r"\s+", " ", text[start:end]).strip()


def _occurrence_signature(text: str, offset: int) -> str:
    line = _source_line_at(text, offset).lower()
    return re.sub(r"\s+", " ", line).strip()


SOURCE_LOCATOR_SCHEMA_VERSION = "1.0"


def normalized_source_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def source_line_hash(value: Any) -> str:
    return hashlib.sha256(normalized_source_line(value).encode("utf-8")).hexdigest()


def source_locator_for_question(
    question: dict[str, Any], *, original_source_block_index: int | None = None
) -> dict[str, Any]:
    line_hash = str(question.get("source_line_hash") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", line_hash):
        line_hash = source_line_hash(question.get("source_line"))
    return {
        "schema_version": SOURCE_LOCATOR_SCHEMA_VERSION,
        "source_question_id": str(
            question.get("source_question_id") or question.get("question_id") or ""
        ),
        "source_page": question.get("source_page"),
        "parent_heading": question.get("source_heading_major"),
        "source_line_hash": line_hash,
        "source_character_offset": question.get("source_character_offset"),
        "original_source_block_index": (
            original_source_block_index
            if original_source_block_index is not None
            else question.get("source_block_index")
        ),
    }


def derive_source_locator(
    normalized: dict[str, Any], question_id: str, block_index: int
) -> dict[str, Any] | None:
    blocks = flatten_units(normalized)
    if not 0 <= block_index < len(blocks):
        return None
    block = blocks[block_index]
    if block.get("layout"):
        layout = block["layout"]
        if layout.get("question_id") != question_id or layout.get("role") == "continuation":
            return None
        return source_locator_for_question({
            "question_id": question_id,
            "source_page": block["page"],
            "source_heading_major": layout.get("parent_heading"),
            "source_line": block["source"],
            "source_character_offset": 0,
            "source_block_index": block_index,
        })
    source = str(block.get("source") or "")
    occurrences = [item for item in _question_occurrences(source) if item[1] == question_id]
    if len(occurrences) != 1:
        return None
    offset, _ = occurrences[0]
    headings = [
        (match.start(), match.group(1)) for match in QUESTION_HEADING_RE.finditer(source)
        if match.start() <= offset
    ]
    line = _source_line_at(source, offset)
    return source_locator_for_question({
        "question_id": question_id,
        "source_page": _source_page_at(source, offset, block.get("page")),
        "source_heading_major": headings[-1][1] if headings else None,
        "source_line": line,
        "source_character_offset": offset,
        "source_block_index": block_index,
    }, original_source_block_index=block_index)


def qtuple(qid: str) -> tuple[int, ...]:
    return tuple(int(p) for p in qid.split("."))


def observed_document_total(normalized: dict[str, Any]) -> int | None:
    """Return the last explicit source TOTAL without inventing a default."""
    text = "\n".join(
        " | ".join(str(cell) for cell in block.get("cells", []))
        for block in flatten_units(normalized)
    )
    values = [
        int(value) for value in DOCUMENT_TOTAL_RE.findall(text)
        if 1 <= int(value) <= 999
    ]
    return values[-1] if values else None


def semantic_for_code(code: str | None, descriptor: str) -> str:
    c = re.sub(r"\s+", "", (code or "").upper())
    if c in {"SR", "S-R"}:
        c = "S/R"
    d = descriptor.lower()
    if c == "M":
        return "method"
    if c == "A":
        return "accuracy"
    if c == "CA":
        return "consistent_accuracy"
    if c == "F":
        if "formula" in d:
            return "formula"
        if "fac" in d or "factor" in d:
            return "factorisation"
        return "formula_or_factorisation"
    if c == "S":
        return "statement_or_substitution_or_simplification"
    if c == "R":
        return "reason"
    if c == "S/R":
        return "statement_reason"
    if c == "SF":
        return "substitution"
    if c == "AO":
        return "answer_only"
    if "formula" in d:
        return "formula"
    if "sub" in d:
        return "substitution"
    if "fac" in d or "factor" in d:
        return "factorisation"
    if "statement" in d and "reason" in d:
        return "statement_reason"
    if "statement" in d:
        return "statement"
    if "reason" in d:
        return "reason"
    if "conclusion" in d:
        return "conclusion"
    if "interval" in d or "bracket" in d:
        return "answer"
    if "answer" in d or "ans" in d:
        return "answer"
    if "method" in d:
        return "method"
    if "deriv" in d:
        return "method"
    if "simpl" in d:
        return "simplification"
    if "equation" in d or "equns" in d:
        return "statement"
    if "shape" in d or "point" in d:
        return "graph_feature"
    return "other"


def _looks_like_descriptor(rest: str) -> bool:
    r = rest.strip().lower()
    if not r:
        return False
    if CODE_RE.match(r):
        return True
    return r.startswith(MARK_DESCRIPTOR_PREFIXES)


def _parse_numeric_mark(fragment: str) -> dict[str, Any] | None:
    compact = re.match(r"(?i)^\s*(\d+)([A-Za-z].*)$", fragment)
    if compact:
        count = int(compact.group(1))
        compact_rest = compact.group(2).strip()

        # Prefer known descriptive words over treating their first letter as
        # a shorthand code, e.g. "1interval", "1formula", "1sub".
        if compact_rest.lower().startswith(MARK_DESCRIPTOR_PREFIXES):
            return {
                "count": count,
                "code": None,
                "descriptor": compact_rest,
                "semantic": semantic_for_code(None, compact_rest),
                "source": fragment.strip(),
                "notation": "shorthand_compact_descriptor",
            }

        attached_code = re.match(r"(?i)^(S\s*[/\-]?\s*R|CA|SF|AO|M|A|F|S|R)(.*)$", compact_rest)
        if attached_code:
            raw_code = re.sub(r"\s+", "", attached_code.group(1).upper())
            code = "S/R" if raw_code in {"SR", "S-R"} else raw_code
            rest = attached_code.group(2).strip()
            return {
                "count": count,
                "code": code,
                "descriptor": rest,
                "semantic": semantic_for_code(code, rest),
                "source": fragment.strip(),
                "notation": "shorthand_attached",
            }

    normal = re.match(r"(?i)^\s*(\d+)\s+(.*)$", fragment)
    if not normal:
        return None
    count = int(normal.group(1))
    rest = normal.group(2).strip()
    code = None
    cm = re.match(r"(?i)^(S\s*[/\-]?\s*R|CA|SF|AO|M|A|F|S|R)\b", rest)
    if cm:
        raw_code = re.sub(r"\s+", "", cm.group(1).upper())
        code = "S/R" if raw_code in {"SR", "S-R"} else raw_code
        rest = rest[cm.end():].strip()
    elif not _looks_like_descriptor(rest):
        return None

    return {
        "count": count,
        "code": code,
        "descriptor": rest,
        "semantic": semantic_for_code(code, rest),
        "source": fragment.strip(),
        "notation": "shorthand",
    }


def parse_mark_points(text: str) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        primary = _parse_numeric_mark(stripped)
        inline_codes = list(INLINE_CODE_RE.finditer(stripped))
        # Explicit numeric shorthand already carries the count. Decorative
        # ticks on the same line must not duplicate it.
        check = None if primary or inline_codes else CHECK_RE.search(stripped)
        if check:
            marks = check.group(1)
            descriptor = stripped[check.end():].strip(" ;:-") or stripped[:check.start()].strip(" ;:-")
            explicit_ca = bool(re.search(r"\(\s*C\.?A\.?\s*\)", descriptor, re.I))
            code = "CA" if explicit_ca else None
            points.append({
                "count": len(marks),
                "code": code,
                "descriptor": descriptor,
                "semantic": semantic_for_code(code, descriptor),
                "source": stripped,
                "notation": "tick",
            })
            continue

        if primary:
            points.append(primary)

        for m in inline_codes:
            if m.start() == 0:
                continue
            descriptor = stripped[m.end():].strip()
            points.append({
                "count": int(m.group(1)),
                "code": "S/R" if re.sub(r"\s+", "", m.group(2).upper()) in {"SR", "S-R"} else re.sub(r"\s+", "", m.group(2).upper()),
                "descriptor": descriptor,
                "semantic": semantic_for_code(m.group(2), descriptor),
                "source": stripped[m.start():].strip(),
                "notation": "shorthand_inline",
            })
    return points


def printed_allocations(text: str) -> list[int]:
    values: list[int] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        for m in PAREN_NUMBER_RE.finditer(stripped):
            before = stripped[:m.start()].strip().lower()
            after = stripped[m.end():].strip().lower()

            if re.search(r"\b(sub|into|equation|eqn|line|from)\s*$", before):
                continue
            if after and not after.startswith("mark"):
                if not re.fullmatch(r"(?:\(\d{1,2}\)\s*)+", after):
                    continue
            values.append(int(m.group(1)))
    return values


def _base_mark_total(points: list[dict[str, Any]]) -> tuple[int, str]:
    if not points:
        return 0, "none"

    if (
        len(points) >= 2
        and all(p.get("code") in {"A", "CA"} for p in points)
        and all("correct" in p.get("descriptor", "").lower() for p in points)
    ):
        return max(p["count"] for p in points), "conditional_accuracy"

    return sum(p["count"] for p in points), "additive"


def effective_mark_total(
    points: list[dict[str, Any]],
    marking_text: str = "",
) -> tuple[int, str]:
    if re.search(r"(?im)^\s*OR\s*$", marking_text):
        branches = re.split(r"(?im)^\s*OR\s*$", marking_text)
        totals: list[int] = []
        for branch in branches:
            branch_points = parse_mark_points(branch)
            total, _ = _base_mark_total(branch_points)
            if total:
                totals.append(total)
        if totals:
            return max(totals), "alternative_max"

    return _base_mark_total(points)


def _partition_mark_points(
    points: list[dict[str, Any]],
    allocations: list[int],
) -> list[list[dict[str, Any]]] | None:
    if not points or not allocations:
        return None

    result: list[list[dict[str, Any]]] = []
    cursor = 0
    for target in allocations:
        part: list[dict[str, Any]] = []
        total = 0
        while cursor < len(points) and total < target:
            item = points[cursor]
            part.append(item)
            total += item["count"]
            cursor += 1
        if total != target:
            return None
        result.append(part)

    if cursor != len(points):
        return None
    return result


def flatten_units(normalized: dict[str, Any]) -> list[dict[str, Any]]:
    content = normalized["content"]
    if document_map := content.get("document_map"):
        return [{
            "kind": "page",
            "source": block["text"],
            "marking": "",
            "allocation": (block.get("allocation") or {}).get("text", ""),
            "cells": [block["text"]],
            "page": block["page"],
            "layout": block,
        } for block in document_map["blocks"]]
    units = content.get("units")
    if units is None:
        result = []
        for page in content.get("pages", []):
            text = page.get("effective_text", "")
            result.append({
                "kind": "page",
                "source": text,
                "marking": "",
                "allocation": "",
                "cells": [text],
                "page": page.get("page"),
            })
        return result

    media_by_row: dict[tuple[int, int | None], list[dict[str, Any]]] = {}
    for entity in content.get("media_entities", []):
        media_by_row.setdefault(
            (int(entity.get("source_unit_index") or 0), entity.get("table_row_index")), []
        ).append(entity)

    blocks: list[dict[str, Any]] = []
    for unit_index, unit in enumerate(units):
        if unit.get("type") == "paragraph":
            text = unit.get("text", "")
            media = media_by_row.get((unit_index, None), [])
            if text.strip() or media:
                blocks.append({
                    "kind": "paragraph",
                    "source": text,
                    "marking": "",
                    "allocation": "",
                    "cells": [text],
                    "unit_index": unit_index,
                    "media": media,
                })
        elif unit.get("type") == "table":
            for row_index, row in enumerate(unit.get("rows", [])):
                cells = [cell.get("text", "") for cell in row]
                media = media_by_row.get((unit_index, row_index), [])
                if not any(c.strip() for c in cells) and not media:
                    continue

                if len(cells) == 1:
                    source = cells[0]
                    marking = ""
                    allocation = ""
                elif len(cells) == 2:
                    source = cells[0]
                    marking = cells[1]
                    allocation = cells[1]
                elif len(cells) == 3:
                    source = "\n".join(cells[:2])
                    marking = cells[2]
                    allocation = cells[2]
                else:
                    source = "\n".join(cells[:-2])
                    marking = cells[-2]
                    allocation = cells[-1]

                blocks.append({
                    "kind": "table_row",
                    "source": source,
                    "marking": marking,
                    "allocation": allocation,
                    "cells": cells,
                    "unit_index": unit_index,
                    "row_index": row_index,
                    "media": media,
                })
    return blocks


def add_exception(
    exceptions: list[dict[str, Any]],
    *,
    level: str,
    category: str,
    affected_id: str | None,
    message: str,
    suggestions: list[dict[str, Any]] | None = None,
) -> None:
    exceptions.append({
        "level": level,
        "category": category,
        "affected_id": affected_id,
        "message": message,
        "suggestions": suggestions or [],
    })


def _is_parent_in_same_block(qid: str, qids: list[str]) -> bool:
    prefix = qid + "."
    return any(other != qid and other.startswith(prefix) for other in qids)


def _infer_missing_between(prev_qid: str | None, next_qids: list[str]) -> str | None:
    if prev_qid is None or not next_qids:
        return None
    prev = qtuple(prev_qid)
    nxt = qtuple(next_qids[0])
    if len(prev) >= 2 and len(nxt) >= 2 and prev[0] == nxt[0]:
        if nxt[1] == prev[1] + 2:
            return f"{prev[0]}.{prev[1] + 1}"
    return None


def extract_structure(normalized: dict[str, Any]) -> dict[str, Any]:
    blocks = flatten_units(normalized)
    questions: list[dict[str, Any]] = []
    exceptions: list[dict[str, Any]] = []
    subtotals: list[dict[str, Any]] = []
    unlabeled_mark_blocks: list[dict[str, Any]] = []

    current_major: int | None = None
    previous_leaf_qid: str | None = None
    current_heading_major: int | None = None
    detected_qids: list[str] = []
    block_qids: dict[int, list[str]] = {}
    block_occurrences: dict[int, list[dict[str, Any]]] = {}
    seen_extracted_occurrences: dict[tuple[str, int | None, str], int] = {}
    seen_extracted_subtotals: dict[tuple[int, int | None, str], int] = {}

    for idx, block in enumerate(blocks):
        source = block["source"]
        occurrences: list[dict[str, Any]] = []
        layout = block.get("layout")
        if layout:
            planned = [(0, layout["question_id"])] if layout.get("question_id") else []
        else:
            planned = _question_occurrences(source)
        for offset, qid in planned:
            source_page = block["page"] if layout else _source_page_at(source, offset, block.get("page"))
            signature = _occurrence_signature(source, offset)
            extraction_key = (qid, source_page, signature)
            prior_block = seen_extracted_occurrences.get(extraction_key)
            if not layout and prior_block is not None and prior_block != idx:
                continue
            seen_extracted_occurrences.setdefault(extraction_key, idx)
            occurrences.append({
                "offset": offset,
                "question_id": qid,
                "source_block_index": idx,
                "source_page": source_page,
                "source_line": _source_line_at(source, offset),
                "is_heading": bool(
                    QUESTION_HEADING_RE.match(source, offset)
                ),
            })
        block_occurrences[idx] = occurrences
        block_qids[idx] = list(dict.fromkeys(
            item["question_id"] for item in occurrences
        ))

    for idx, block in enumerate(blocks):
        source = block["source"]
        marking = block["marking"]
        allocation_text = block["allocation"]
        combined = "\n".join(block["cells"])
        layout = block.get("layout")

        qids = block_qids[idx]
        allocs = printed_allocations(allocation_text)
        subtotal_matches = [
            match for match in SUBTOTAL_RE.finditer(combined)
            if (layout is None or layout["role"] == "subtotal")
            and not DOCUMENT_TOTAL_RE.search(_source_line_at(combined, match.start()))
        ]
        all_points = parse_mark_points(marking)

        effective_occurrences = block_occurrences[idx]
        heading_positions = [
            (item["offset"], int(item["question_id"]))
            for item in effective_occurrences
            if item["is_heading"]
        ]
        for match in subtotal_matches:
            source_page = block["page"] if layout else _source_page_at(combined, match.start(), block.get("page"))
            context = _source_line_at(combined, match.start()).lower()
            extraction_key = (int(match.group(1)), source_page, context)
            prior_block = seen_extracted_subtotals.get(extraction_key)
            if prior_block is not None and prior_block != idx:
                continue
            seen_extracted_subtotals.setdefault(extraction_key, idx)
            preceding = [
                item["question_id"] for item in effective_occurrences
                if item["offset"] < match.start()
            ]
            owner = preceding[-1] if preceding else previous_leaf_qid
            preceding_headings = [
                major for offset, major in heading_positions
                if offset < match.start()
            ]
            resolved_major = (
                preceding_headings[-1]
                if preceding_headings
                else current_heading_major
            )
            if resolved_major is None and owner:
                resolved_major = qtuple(owner)[0]
            subtotals.append({
                "value": int(match.group(1)),
                "after_question": owner,
                "resolved_major_question": (
                    str(resolved_major) if resolved_major is not None else None
                ),
                "block_index": idx,
                "source_provenance": {
                    "kind": "explicit_bracketed_subtotal",
                    "question_id": owner,
                    "resolved_major_question": (
                        str(resolved_major) if resolved_major is not None else None
                    ),
                    "page": source_page,
                    **({"bbox": layout["bbox"], "logical_page": layout["logical_page"]} if layout else {}),
                    "source_block_index": idx,
                    "character_offset": match.start(),
                },
            })

        if not qids:
            if allocs and source.strip():
                next_qids: list[str] = []
                for j in range(idx + 1, len(blocks)):
                    if block_qids[j]:
                        next_qids = block_qids[j]
                        break
                inferred = _infer_missing_between(previous_leaf_qid, next_qids)
                unlabeled_mark_blocks.append({
                    "block_index": idx,
                    "printed_allocations": allocs,
                    "candidate": inferred,
                })
                add_exception(
                    exceptions,
                    level="amber",
                    category="unlabeled_mark_bearing_question",
                    affected_id=inferred,
                    message=(
                        "A mark-bearing memo row has no printed question identifier"
                        + (f"; sequence suggests {inferred}." if inferred else ".")
                    ),
                    suggestions=(
                        [{"kind": "review_numbering", "candidate": inferred}]
                        if inferred else []
                    ),
                )
            continue

        detected_qids.extend(qids)
        occurrence_by_qid = {
            item["question_id"]: item for item in effective_occurrences
        }
        leaf_qids = [q for q in qids if not _is_parent_in_same_block(q, qids)]
        context_qids = [q for q in qids if q not in leaf_qids]
        for position, item in enumerate(effective_occurrences):
            if not item["is_heading"]:
                continue
            next_heading = next(
                (
                    later["offset"]
                    for later in effective_occurrences[position + 1:]
                    if later["is_heading"]
                ),
                len(source),
            )
            if any(
                not later["is_heading"]
                and item["offset"] < later["offset"] < next_heading
                for later in effective_occurrences
            ):
                context_qids.append(item["question_id"])
        context_qids = list(dict.fromkeys(context_qids))

        allocation_by_qid: dict[str, int | None] = {q: None for q in qids}
        points_by_qid: dict[str, list[dict[str, Any]]] = {q: [] for q in qids}
        mode_by_qid: dict[str, str] = {q: "none" for q in qids}

        if len(leaf_qids) == len(allocs) and leaf_qids:
            for q, a in zip(leaf_qids, allocs):
                allocation_by_qid[q] = a

            partition = _partition_mark_points(all_points, allocs)
            if partition is not None and len(partition) == len(leaf_qids):
                for q, pts in zip(leaf_qids, partition):
                    points_by_qid[q] = pts
                    mode_by_qid[q] = "partitioned"
            elif len(leaf_qids) == 1:
                points_by_qid[leaf_qids[0]] = all_points
        elif len(leaf_qids) == 1 and len(allocs) == 1:
            q = leaf_qids[0]
            allocation_by_qid[q] = allocs[0]
            points_by_qid[q] = all_points
        else:
            if len(leaf_qids) > 1 and allocs:
                add_exception(
                    exceptions,
                    level="amber",
                    category="question_allocation_pairing_ambiguous",
                    affected_id=",".join(leaf_qids),
                    message="Multiple leaf question identifiers share a row but printed allocations cannot be paired deterministically.",
                )
            if len(leaf_qids) == 1:
                points_by_qid[leaf_qids[0]] = all_points

        for qid in qids:
            qt = qtuple(qid)
            major = qt[0]
            if layout and layout["role"] == "continuation":
                continue
            is_context = layout["context_only"] if layout else qid in context_qids
            occurrence = occurrence_by_qid[qid]
            preceding_heading = next(
                (
                    int(item["question_id"])
                    for item in reversed(effective_occurrences)
                    if item["is_heading"] and item["offset"] <= occurrence["offset"]
                ),
                current_heading_major,
            )

            if (
                len(qt) >= 2
                and preceding_heading is not None
                and major != preceding_heading
            ):
                add_exception(
                    exceptions,
                    level="red",
                    category="question_parent_heading_mismatch",
                    affected_id=qid,
                    message=(
                        f"Question identifier {qid} appears under QUESTION "
                        f"{preceding_heading}."
                    ),
                    suggestions=[{
                        "source_question_id": qid,
                        "heading_question_id": str(preceding_heading),
                        "source_page": occurrence["source_page"],
                        "source_block_index": idx,
                        "character_offset": occurrence["offset"],
                    }],
                )

            if not is_context:
                if current_major is not None and major > current_major + 1:
                    add_exception(
                        exceptions,
                        level="red",
                        category="major_question_gap",
                        affected_id=qid,
                        message=f"Question numbering jumps from major question {current_major} to {major}.",
                    )
                current_major = max(current_major or major, major)

                if previous_leaf_qid is not None:
                    prev = qtuple(previous_leaf_qid)
                    if len(prev) == len(qt) and len(qt) >= 2 and prev[0] == qt[0]:
                        for pos in range(1, len(qt)):
                            if qt[:pos] == prev[:pos] and qt[pos] > prev[pos] + 3:
                                candidate = ".".join(
                                    map(str, (*qt[:pos], prev[pos] + 1, *qt[pos + 1:]))
                                )
                                add_exception(
                                    exceptions,
                                    level="amber",
                                    category="numbering_jump",
                                    affected_id=qid,
                                    message=f"Question identifier {qid} contains an unusually large numbering jump after {previous_leaf_qid}.",
                                    suggestions=[{
                                        "kind": "review_numbering",
                                        "candidate": candidate,
                                    }],
                                )
                                break

            printed = allocation_by_qid.get(qid)
            pts = points_by_qid.get(qid, [])
            computed, calc_mode = effective_mark_total(pts, marking)
            if mode_by_qid.get(qid) == "partitioned":
                calc_mode = "partitioned"

            if not is_context and len(leaf_qids) == 1 and len(allocs) > 1:
                add_exception(
                    exceptions,
                    level="red",
                    category="multiple_printed_allocations",
                    affected_id=qid,
                    message=f"Question {qid} has multiple printed mark allocations in one marking cell.",
                )

            if not is_context and printed is not None and computed and printed != computed:
                add_exception(
                    exceptions,
                    level="amber",
                    category="mark_arithmetic_mismatch",
                    affected_id=qid,
                    message=f"Question {qid} prints ({printed}) marks but deterministic shorthand counting yields {computed}.",
                )

            questions.append({
                "question_id": qid,
                "path": list(qt),
                "depth": len(qt),
                "context_only": is_context,
                "source_block_index": idx,
                "printed_marks": printed,
                "computed_shorthand_marks": computed if computed else None,
                "mark_calculation_mode": calc_mode,
                "mark_points": pts,
                "source_preview": source[:240],
                "source_page": occurrence["source_page"],
                "source_character_offset": occurrence["offset"],
                "source_line": occurrence["source_line"],
                "source_line_hash": source_line_hash(occurrence["source_line"]),
                "source_heading_major": (
                    str(preceding_heading)
                    if preceding_heading is not None else None
                ),
                **({
                    "source_question_id": qid,
                    "source_parent_question_id": ".".join(qid.split(".")[:-1]) or None,
                    "source_logical_page": layout["logical_page"],
                    "source_region": layout["region"],
                    "source_region_asset": layout["asset_path"],
                    "source_label_bbox": layout["bbox"],
                } if layout else {}),
                **({"printed_marks_source": {
                    "file_id": "source_1", "page": occurrence["source_page"],
                    "logical_page": layout["logical_page"], "quote": layout["allocation"]["text"],
                    "bbox": layout["allocation"]["bbox"], "source_block_index": idx,
                    "source_character_offset": occurrence["offset"],
                }} if layout and layout["allocation"] else {}),
            })

            if not is_context:
                previous_leaf_qid = qid

        if heading_positions:
            current_heading_major = heading_positions[-1][1]

    occurrences_by_qid: dict[str, list[dict[str, Any]]] = {}
    for idx, occurrences in block_occurrences.items():
        layout = blocks[idx].get("layout") or {}
        if layout.get("role") == "continuation":
            continue
        for occurrence in occurrences:
            occurrences_by_qid.setdefault(occurrence["question_id"], []).append(
                occurrence
            )
    for qid, occurrences in occurrences_by_qid.items():
        if len(occurrences) <= 1:
            continue
        add_exception(
            exceptions,
            level="red",
            category="duplicate_question_identifier",
            affected_id=qid,
            message=f"Question identifier {qid} appears more than once.",
            suggestions=[{
                "occurrences": [
                    {
                        "source_page": item["source_page"],
                        "source_block_index": item["source_block_index"],
                        "character_offset": item["offset"],
                        "source_line": item["source_line"],
                        **({"source_region": blocks[item["source_block_index"]]["layout"]["region"],
                            "source_region_asset": blocks[item["source_block_index"]]["layout"]["asset_path"]}
                           if blocks[item["source_block_index"]].get("layout") else {}),
                    }
                    for item in occurrences
                ]
            }],
        )

    represented: set[tuple[int, ...]] = set()
    for q in detected_qids:
        qt = qtuple(q)
        for n in range(1, len(qt) + 1):
            represented.add(qt[:n])

    by_parent: dict[tuple[int, ...], list[int]] = {}
    for prefix in represented:
        if len(prefix) >= 2:
            by_parent.setdefault(prefix[:-1], []).append(prefix[-1])

    existing_exception_ids = {
        (e["category"], e.get("affected_id")) for e in exceptions
    }

    for parent, children in by_parent.items():
        vals = sorted(set(children))
        for a, b in zip(vals, vals[1:]):
            if b == a + 2:
                missing_tuple = (*parent, a + 1)
                if missing_tuple in represented:
                    continue
                missing = ".".join(map(str, missing_tuple))
                if any(
                    e.get("affected_id") == missing
                    and e["category"] == "unlabeled_mark_bearing_question"
                    for e in exceptions
                ):
                    continue
                key = ("possible_missing_question", missing)
                if key not in existing_exception_ids:
                    add_exception(
                        exceptions,
                        level="amber",
                        category="possible_missing_question",
                        affected_id=missing,
                        message=f"Question sequence suggests that {missing} may be missing.",
                        suggestions=[{"kind": "review_numbering", "candidate": missing}],
                    )
                    existing_exception_ids.add(key)

    subtotal_sum = sum(x["value"] for x in subtotals)
    observed_total = observed_document_total(normalized)
    if subtotals and observed_total is not None and subtotal_sum != observed_total:
        add_exception(
            exceptions,
            level="amber",
            category="subtotal_sum_unexpected",
            affected_id=None,
            message=(
                f"Detected question subtotals sum to {subtotal_sum}, but the source "
                f"TOTAL is {observed_total}."
            ),
        )

    for qid in detected_qids:
        qt = qtuple(qid)
        if len(qt) >= 2 and qt[1] >= 10:
            already_flagged = any(
                e.get("affected_id") == qid and e["category"] == "numbering_jump"
                for e in exceptions
            )
            if not already_flagged:
                add_exception(
                    exceptions,
                    level="amber",
                    category="suspicious_question_identifier",
                    affected_id=qid,
                    message=f"Question identifier {qid} is structurally unusual and must be confirmed rather than silently normalised.",
                    suggestions=[],
                )

    red = sum(1 for e in exceptions if e["level"] == "red")
    amber = sum(1 for e in exceptions if e["level"] == "amber")

    return {
        "schema_version": "1.1",
        "phase": "phase3_structure_calibrated",
        "job_id": normalized["job_id"],
        "questions": questions,
        "subtotals": subtotals,
        "unlabeled_mark_blocks": unlabeled_mark_blocks,
        "summary": {
            "detected_identifier_count": len(questions),
            "leaf_question_count": sum(1 for q in questions if not q["context_only"]),
            "unique_question_count": len(set(detected_qids)),
            "subtotal_count": len(subtotals),
            "subtotal_sum": subtotal_sum,
            "observed_document_total": observed_total,
            "amber_count": amber,
            "red_count": red,
            "review_required": bool(exceptions),
        },
        "exceptions": exceptions,
    }
