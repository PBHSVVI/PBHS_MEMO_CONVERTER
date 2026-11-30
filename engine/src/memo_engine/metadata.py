from __future__ import annotations

import json
import re
from typing import Any

SUPPORTED_FIELDS = ("subject", "paper", "exam_type", "year", "grade_label", "duration_minutes")
REQUIRED_REVIEW_FIELDS = ("grade_label", "duration_minutes")
MAX_TEACHER_METADATA_BYTES = 4096
_OUTER_KEYS = {"schema_version", "values", "confirmed_absent"}
_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_PAPER_RE = re.compile(r"(?i)\bPAPER\s*([12])\b")
_GRADE_RE = re.compile(r"\b((?i:FORM|GRADE))\s*([0-9]{1,2}|[IVXivxl]{1,5})\b")
_ROMAN_FORMS = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII")
_DURATION_RE = re.compile(r"(?i)\bTIME\s*[:=-]?\s*(\d+(?:[.,]\d+)?)\s*HOURS?\b")
_ASSESSMENT_TYPES = (
    "PREPARATORY EXAMINATION",
    "STANDARDISED TEST",
    "CLASS TEST",
    "INVESTIGATION",
    "EXAMINATION",
)
_ASSESSMENT_TYPE_PATTERN = "|".join(
    re.escape(value) for value in _ASSESSMENT_TYPES
)
_LABELLED_ASSESSMENT_RE = re.compile(
    rf"(?i)^(?:ASSESSMENT(?:\s+TYPE)?|TYPE)\s*[:=-]\s*({_ASSESSMENT_TYPE_PATTERN})$"
)
_QUESTION_START_RE = re.compile(
    r"(?i)^(?:QUESTION\s+\d+\b|\d+(?:\.\d+)+(?:\s|$)|\d+[.)]\s)"
)
_COMPOSITE_HEADER_SIGNAL_RE = re.compile(
    r"\b(?:MATHEMATICS|PAPER\s*[12]|(?:FORM|GRADE)\s*\d{1,2}|20\d{2}|TIME\s*[:=-])\b"
)
_MONTH_YEAR_RE = re.compile(
    r"(?i)\b(JANUARY|FEBRUARY|MARCH|APRIL|MAY|JUNE|"
    r"JULY|AUGUST|SEPTEMBER|OCTOBER|NOVEMBER|DECEMBER)\s+(20\d{2})\b"
)


class MetadataValidationError(ValueError):
    pass


def _grade_label(text: str) -> str | None:
    match = _GRADE_RE.fullmatch(text)
    if not match:
        return None
    kind = match[1].upper()
    label = match[2]
    if label.isdecimal():
        number = int(label)
    elif kind == "FORM" and (roman := label.replace("l", "I").upper()) in _ROMAN_FORMS:
        number = _ROMAN_FORMS.index(roman) + 1
    else:
        return None
    return f"{kind} {number}" if 1 <= number <= 13 else None


def _compact_text(value: Any, *, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise MetadataValidationError(f"{field} must be text")
    result = re.sub(r"\s+", " ", value).strip()
    if not result or len(result) > maximum:
        raise MetadataValidationError(f"{field} must contain between 1 and {maximum} characters")
    return result


def normalize_field(field: str, value: Any) -> str | int:
    if field == "subject":
        return _compact_text(value, field=field, maximum=80).upper()
    if field == "exam_type":
        return _compact_text(value, field=field, maximum=80).upper()
    if field == "paper":
        match = re.fullmatch(r"(?i)PAPER\s*([12])", _compact_text(value, field=field, maximum=20))
        if not match:
            raise MetadataValidationError("paper must be PAPER 1 or PAPER 2")
        return f"PAPER {match.group(1)}"
    if field == "grade_label":
        label = _grade_label(_compact_text(value, field=field, maximum=20))
        if label is None:
            raise MetadataValidationError("grade_label must be a value such as FORM 5 or GRADE 12")
        return label
    if field == "year":
        if isinstance(value, bool) or not isinstance(value, int) or not 2000 <= value <= 2100:
            raise MetadataValidationError("year must be a four-digit assessment year")
        return value
    if field == "duration_minutes":
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 720:
            raise MetadataValidationError("duration_minutes must be an integer from 1 to 720")
        return value
    raise MetadataValidationError(f"unknown teacher metadata field: {field}")


def normalize_teacher_metadata(payload: Any) -> dict[str, Any]:
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise MetadataValidationError("teacher_metadata must be an object")
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise MetadataValidationError("teacher_metadata must be valid JSON") from exc
    if len(encoded.encode("utf-8")) > MAX_TEACHER_METADATA_BYTES:
        raise MetadataValidationError("teacher_metadata is too large")
    unknown_outer = set(payload) - _OUTER_KEYS
    if unknown_outer:
        raise MetadataValidationError("unknown teacher_metadata keys: " + ", ".join(sorted(unknown_outer)))
    if payload.get("schema_version", "1.0") != "1.0":
        raise MetadataValidationError("unsupported teacher_metadata schema_version")
    raw_values = payload.get("values", {})
    if not isinstance(raw_values, dict):
        raise MetadataValidationError("teacher_metadata.values must be an object")
    unknown_values = set(raw_values) - set(SUPPORTED_FIELDS)
    if unknown_values:
        raise MetadataValidationError("unknown teacher metadata fields: " + ", ".join(sorted(unknown_values)))
    values = {field: normalize_field(field, value) for field, value in raw_values.items()}
    raw_absent = payload.get("confirmed_absent", [])
    if not isinstance(raw_absent, list) or any(not isinstance(field, str) for field in raw_absent):
        raise MetadataValidationError("confirmed_absent must be a list of field names")
    unknown_absent = set(raw_absent) - set(SUPPORTED_FIELDS)
    if unknown_absent:
        raise MetadataValidationError("unknown confirmed_absent fields: " + ", ".join(sorted(unknown_absent)))
    confirmed_absent = sorted(set(raw_absent), key=SUPPORTED_FIELDS.index)
    overlap = set(values) & set(confirmed_absent)
    if overlap:
        raise MetadataValidationError("fields cannot have both a value and confirmed absence: " + ", ".join(sorted(overlap)))
    return {"schema_version": "1.0", "values": values, "confirmed_absent": confirmed_absent}


def _single_candidate(candidates: set[str | int]) -> tuple[str | int | None, list[str | int]]:
    ordered = sorted(candidates, key=str)
    if len(ordered) == 1:
        return ordered[0], []
    return (None, ordered) if ordered else (None, [])


def _header_lines(text: str) -> list[str]:
    header_lines: list[str] = []
    for raw_line in (text or "").splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        if not line:
            continue
        if _QUESTION_START_RE.match(line) or re.match(r"(?i)^INSTRUCTIONS\b", line):
            break
        header_lines.append(line)
        if len(header_lines) >= 30:
            break

    return header_lines


def extract_assessment_month(text: str, year: int | None) -> str | None:
    months = {
        match[1].upper() for line in _header_lines(text)
        for match in _MONTH_YEAR_RE.finditer(line) if int(match[2]) == year
    }
    return next(iter(months)) if len(months) == 1 else None


def _assessment_type_candidates(text: str) -> set[str | int]:
    candidates: set[str | int] = set()
    for line in _header_lines(text):
        upper = line.upper().replace("STANDARDIZED TEST", "STANDARDISED TEST")
        if upper in _ASSESSMENT_TYPES:
            candidates.add(upper)
            continue
        labelled = _LABELLED_ASSESSMENT_RE.fullmatch(upper)
        if labelled:
            candidates.add(labelled.group(1).upper())
            continue
        # Preserve compact legacy headers that place several source fields on
        # one all-uppercase line. Requiring a second header signal prevents
        # ordinary mathematical prose from becoming assessment metadata.
        if line == line.upper() and _COMPOSITE_HEADER_SIGNAL_RE.search(upper):
            matches = {
                assessment_type
                for assessment_type in _ASSESSMENT_TYPES
                if re.search(rf"\b{re.escape(assessment_type)}\b", upper)
            }
            if "PREPARATORY EXAMINATION" in matches:
                matches.discard("EXAMINATION")
            candidates.update(matches)
    return candidates


def extract_source_metadata(text: str) -> tuple[dict[str, Any], dict[str, list[Any]]]:
    source_text = "\n".join(_header_lines(text))
    upper = source_text.upper()
    candidate_sets: dict[str, set[str | int]] = {
        "subject": {"MATHEMATICS"} if re.search(r"\bMATHEMATICS\b", upper) else set(),
        "paper": {f"PAPER {value}" for value in _PAPER_RE.findall(source_text)},
        "exam_type": _assessment_type_candidates(source_text),
        "year": {int(value) for value in _YEAR_RE.findall(source_text)},
        "grade_label": {label for match in _GRADE_RE.finditer(source_text)
                        if (label := _grade_label(match[0])) is not None},
        "duration_minutes": {int(round(float(value.replace(",", ".")) * 60)) for value in _DURATION_RE.findall(source_text)},
    }
    values: dict[str, Any] = {}
    conflicts: dict[str, list[Any]] = {}
    for field in SUPPORTED_FIELDS:
        value, conflict = _single_candidate(candidate_sets[field])
        values[field] = value
        if conflict:
            conflicts[field] = conflict
    return values, conflicts


def _filing_values(filing: Any) -> dict[str, str | int]:
    if not isinstance(filing, dict) or filing.get("schema_version") != "1.0":
        return {}
    values: dict[str, str | int] = {}
    form, year = filing.get("form"), filing.get("year")
    paper, duration = filing.get("paper"), filing.get("duration")
    if type(form) is int and 1 <= form <= 5:
        values["grade_label"] = f"FORM {form}"
    if type(year) is int and 2000 <= year <= 2100:
        values["year"] = year
    if isinstance(paper, dict) and paper.get("applicability") == "required":
        if type(paper.get("value")) is int and paper["value"] in (1, 2):
            values["paper"] = f"PAPER {paper['value']}"
    if isinstance(duration, dict):
        minutes = duration.get("duration_minutes")
        if type(minutes) is int and 1 <= minutes <= 720:
            values["duration_minutes"] = minutes
    kind = str(filing.get("assessment_type") or "").replace("_", " ").upper()
    if kind in _ASSESSMENT_TYPES:
        values["exam_type"] = kind
    return values


def resolve_document_metadata(
    source_text: str,
    teacher_payload: Any,
    *,
    teacher_metadata_revision: int = 0,
    require_missing_review: bool = True,
    filing_metadata: Any = None,
) -> dict[str, Any]:
    teacher = normalize_teacher_metadata(teacher_payload)
    source, source_conflicts = extract_source_metadata(source_text)
    teacher_values = teacher["values"]
    confirmed_absent = set(teacher["confirmed_absent"])
    filing = _filing_values(filing_metadata)
    filing_conflicts = [
        field for field in ("grade_label", "year", "paper", "duration_minutes")
        if field in filing and source[field] is not None and filing[field] != source[field]
    ]
    effective: dict[str, Any] = {}
    fields: dict[str, dict[str, Any]] = {}
    for field in SUPPORTED_FIELDS:
        source_value = source[field]
        teacher_present = field in teacher_values
        teacher_value = teacher_values.get(field)
        if field in source_conflicts:
            effective_value, provenance = None, "absent"
        elif source_value is not None:
            effective_value, provenance = source_value, "source"
        elif teacher_present:
            effective_value, provenance = teacher_value, "teacher"
        elif field in filing and field not in confirmed_absent:
            effective_value, provenance = filing[field], "filing"
        else:
            effective_value, provenance = None, "absent"
        effective[field] = effective_value
        fields[field] = {
            "field": field,
            "selected_provenance": provenance,
            "source_present": source_value is not None or field in source_conflicts,
            "teacher_present": teacher_present,
            "teacher_conflict_ignored": source_value is not None and teacher_present and teacher_value != source_value,
            "confirmed_absent": field in confirmed_absent,
            "teacher_metadata_revision": int(teacher_metadata_revision or 0),
        }
    missing_fields = [
        field for field in REQUIRED_REVIEW_FIELDS
        if require_missing_review
        and effective[field] is None
        and field not in confirmed_absent
        and field not in source_conflicts
    ]
    return {
        "effective": effective,
        "audit": {
            "schema_version": "1.0",
            "teacher_metadata_revision": int(teacher_metadata_revision or 0),
            "fields": fields,
            "source_conflicts": sorted(source_conflicts),
            **({"filing_conflicts": filing_conflicts} if filing else {}),
        },
        "missing_fields": missing_fields,
        "source_conflicts": source_conflicts,
        "filing_conflicts": filing_conflicts,
        "teacher_metadata": teacher,
    }
