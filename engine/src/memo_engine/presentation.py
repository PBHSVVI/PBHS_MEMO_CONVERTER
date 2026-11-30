"""Deterministic display of admitted working without modifying scoring evidence."""

from __future__ import annotations

import copy
import re
from decimal import Decimal
from fractions import Fraction

from .mathematical_consistency import CHECKED_PASS, check_expression

_NUMBER = r"\d{1,12}(?:(?:[.,]|\{,\})\d{1,8})?"
_SIGNED = rf"[+-]?{_NUMBER}"
_VARIABLE = r"[A-Za-z](?:_(?:\d+|\{\d+\}))?"
_ASSIGNMENT = re.compile(rf"^\s*({_VARIABLE})\s*=\s*(.+)$")
_LINEAR = re.compile(rf"^\s*({_VARIABLE})\s*=\s*({_SIGNED})\s*([A-Za-z])\s*([+-])\s*({_NUMBER})\s*$")
_SUBSTITUTION = re.compile(rf"^\s*({_VARIABLE})\s*=\s*({_SIGNED})\s*\(\s*({_SIGNED})\s*\)\s*([+-])\s*({_NUMBER})\s*$")
_BARE_NUMBER = re.compile(rf"^{_SIGNED}$")
_DECIMAL_DOT = re.compile(r"(?<![\d.,])(\d+)\.(\d+)(?![\d.,])")
_WHOLE_FRACTION = re.compile(r"^(\d+|\([\d+ -]+\))\s*/\s*(\d+)$")
_PRINTABLE_NOTE = re.compile(
    r"^(?:(?:only\s+|do not\s+)?(?:award|accept|allow|deduct|withhold|reject|ignore)\b"
    r"|(?:no (?:marks?|penalty)|any (?:valid|equivalent) (?:answer|method)|alternative method)\b"
    r"|(?:if|when|provided|for)\b[^.!?]*\b(?:award|accept|allow|deduct|withhold|reject)\b)",
    re.IGNORECASE,
)


def decimal_comma(latex: str) -> str:
    """Rewrite unambiguous decimal points, with prose intact."""
    return "".join(
        part if index % 2 else _DECIMAL_DOT.sub(r"\1{,}\2", part)
        for index, part in enumerate(re.split(r"(\\text\{[^{}]*\})", latex))
    )


def display_fractions(latex: str) -> str:
    """Typeset standalone ratios. Leave compound slash expressions alone."""
    parts = latex.split("=")
    for index, part in enumerate(parts):
        match = _WHOLE_FRACTION.fullmatch(part.strip())
        if match and match[2].strip("0"):
            parts[index] = rf"\frac{{{match[1].removeprefix('(').removesuffix(')')}}}{{{match[2]}}}"
    return "=".join(parts)


def _exact_value(expression: str) -> Fraction | None:
    check, value = check_expression(expression)
    if check["status"] == CHECKED_PASS and all(
        item["evaluation_mode"] == "exact" for item in check["relations"]
    ):
        return value
    return None


def _formula_number(value: str) -> Decimal:
    return Decimal(value.replace("{,}", ".").replace(",", "."))


def _math(block: dict) -> str:
    return str((block.get("math") or {}).get("canonical_latex") or "").strip()


def _wrap_as_prose(block: dict, *, shared_context: bool = False) -> None:
    source = str((block.get("math") or {}).get("source_text") or "").strip()
    is_note = source.startswith("Note — ")
    is_sentence = (shared_context and re.match(r"^[A-Z][a-z]+\s", source)
                   and len(re.findall(r"\b[a-z]{2,}\b", source[:80])) >= 4)
    if is_note or is_sentence:
        block.update(type="note" if is_note else "prose", text=source)
        block.pop("math", None)


def _display_expression(block: dict, latex: str) -> None:
    block["math"]["canonical_latex"] = latex


def _one_solution(item: dict) -> list[dict]:
    alternatives = item.get("alternatives", [])
    return alternatives[0]["blocks"] if len(alternatives) == 1 else []


def _substitution_symbols(items: list[dict]) -> None:
    for previous, current in zip(items, items[1:]):
        old_blocks, new_blocks = _one_solution(previous), _one_solution(current)
        if len(old_blocks) != 1 or not new_blocks or "TEACHER_MATH_SOURCE" not in old_blocks[0].get("warnings", []):
            continue
        if not all("TEACHER_MATH_SOURCE" not in block.get("warnings", []) for block in new_blocks):
            continue
        first, second = _LINEAR.fullmatch(_math(old_blocks[0])), _SUBSTITUTION.fullmatch(_math(new_blocks[0]))
        if not first or not second or first[1] == second[1]:
            continue
        if (_formula_number(first[2]), _formula_number(first[4] + first[5])) != (
            _formula_number(second[2]), _formula_number(second[4] + second[5])
        ):
            continue
        # A matching formula and a checked result identify a substitution,
        # including cases where two neighbouring items use similar notation.
        if len(new_blocks) < 2:
            continue
        answer = _ASSIGNMENT.fullmatch(_math(new_blocks[1]))
        if not answer or answer[1] != second[1] or not _BARE_NUMBER.fullmatch(answer[2]):
            continue
        expected = _formula_number(second[2]) * _formula_number(second[3]) + _formula_number(second[4] + second[5])
        if expected != _formula_number(answer[2]):
            continue
        for block in new_blocks[:2]:
            _display_expression(block, f"{first[1]}={_math(block).split('=', 1)[1].strip()}")


def _assembly(first: str, second: str) -> str | None:
    left = _ASSIGNMENT.fullmatch(first)
    right = _ASSIGNMENT.fullmatch(second)
    if left and right and left[1] == right[1] and _BARE_NUMBER.fullmatch(right[2]):
        # The limited numeric checker uses an explicit multiplication operator.
        calculation = re.sub(r"(?<=\d)\s*\(", "*(", left[2])
        value = _exact_value(calculation)
        if value is not None and value == _exact_value(right[2]):
            return f"{first}={right[2]}"
    if left and _BARE_NUMBER.fullmatch(left[2]) and second.startswith(r"\frac{") and "=" not in second:
        value = _exact_value(second)
        if value is not None and value == _exact_value(left[2]):
            return f"{left[1]}={second}={left[2]}"
    if "=" in first and _BARE_NUMBER.fullmatch(second):
        value = _exact_value(first)
        if value is not None and value == _exact_value(second):
            return f"{first}={second}"
    return None


def _assemble_working(branch: dict) -> None:
    assembled: list[dict] = []
    blocks = branch.get("blocks", [])
    duplicates = {
        evidence_id for block in blocks
        for evidence_id in ((block.get("figure") or {}).get("binary_probability_tree") or {}).get(
            "duplicate_visual_evidence_ids", []
        )
    }
    figure_ids = {(block.get("figure") or {}).get("asset_id") for block in blocks if block.get("type") == "figure"}
    for block in blocks:
        duplicate_figure = block.get("display_duplicate_of_figure")
        if duplicate_figure and duplicate_figure in figure_ids:
            continue
        _wrap_as_prose(block)
        evidence = set(block.get("visual_evidence_ids") or [])
        if block.get("type") == "prose" and evidence and evidence <= duplicates:
            continue
        previous = assembled[-1] if assembled else {}
        first, second = _math(previous), _math(block)
        # Keep approved teacher-entered working order and original proof.
        annotations = any(
            re.search(r"(?<=[\d}])\s+(?:\([A-Za-z]|\b[A-Za-z]{3,}\b)",
                      str((row.get("math") or {}).get("source_text") or ""))
            for row in (previous, block)
        )
        if first and second and not annotations and not any(
            "TEACHER_MATH_SOURCE" in row.get("warnings", []) for row in (previous, block)
        ):
            equation = _assembly(first, second)
            if equation:
                _display_expression(previous, equation)
                continue
        assembled.append(block)
    branch["blocks"] = assembled


def present_memo(canonical: dict) -> dict:
    """Build a renderer-only view. Persisted source, decisions and links stay intact."""
    memo = copy.deepcopy(canonical)

    def visit(items: list[dict]) -> None:
        _substitution_symbols(items)
        for item in items:
            if item.get("children"):
                context = item.get("context_blocks") or []
                # A source instruction pointing to an absent sketch does not
                # form part of the displayed working. Keep captured figures.
                has_figure = any(block.get("type") == "figure" for block in context)
                item["context_blocks"] = [block for block in context if has_figure or not re.match(
                    r"(?i)^(?:sketched|drawn|shown)\s+(?:above|below)\b",
                    str((block.get("math") or {}).get("source_text") or block.get("text") or ""),
                )]
                for block in item["context_blocks"]:
                    _wrap_as_prose(block, shared_context=True)
            for branch in item.get("alternatives", []):
                if item.get("primary_source_proof"):
                    branch["blocks"] = [block for block in branch.get("blocks", []) if not _audit_observation(block)]
                _assemble_working(branch)
            visit(item.get("children", []))

    for question in memo.get("questions", []):
        visit(question.get("items", []))
    return memo


def _audit_observation(block: dict) -> bool:
    """The source interpreter's observation segments are evidence, not working."""
    if block.get("source_content_role") != "visual_answer" or not block.get("visual_evidence_ids"):
        return False
    text = str(block.get("text") or (block.get("math") or {}).get("source_text") or "").strip()
    return text.startswith("Note — ") and not _PRINTABLE_NOTE.match(text.removeprefix("Note — "))
