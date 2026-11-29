"""Audit competing corrections made from two generations of the same review."""

from __future__ import annotations

import re
from datetime import datetime


HISTORY_CATEGORY = "post_correction_history_conflict"
HISTORY_OPERATION = "resolve_post_correction_history"
SOURCE_DECISION = "post_correction_source_decision"
GUIDELINE_REVIEW = "marking_interpretation_review"


def occurrence(question: dict) -> dict:
    return {
        "target_id": question["question_id"],
        "source_page": question.get("source_page"),
        "source_block_index": question.get("source_block_index"),
        "source_character_offset": question.get("source_character_offset"),
    }


def _covers(row: dict, target: dict, category: str) -> bool:
    patch = row.get("proposed_patch") or {}
    return (
        row.get("confirmation_status") == "confirmed"
        and patch.get("operation") == "replace_item_content"
        and patch.get("category") == category
        and patch.get("target_id") == target["target_id"]
        and patch.get("source_block_index") == target["source_block_index"]
        and patch.get("replacement_id") in {None, target["target_id"]}
        and patch.get("reinterpretation_method") == "structured_content_editor"
        and bool(patch.get("mark_points"))
    )


def competing_pair(earlier: dict, later: dict, target: dict) -> bool:
    if not (_covers(earlier, target, SOURCE_DECISION) and _covers(later, target, GUIDELINE_REVIEW)):
        return False
    try:
        original_time = datetime.fromisoformat(str(earlier.get("confirmed_at")))
        later_time = datetime.fromisoformat(str(later.get("confirmed_at")))
        if original_time >= later_time:
            return False
    except (ValueError, TypeError):
        return False
    original, reintroduced = (row["proposed_patch"] for row in (earlier, later))

    def scheme(patch):
        return [(p.get("code"), p.get("count"), " ".join((p.get("descriptor") or "").split()))
                for p in patch["mark_points"]]

    def working(patch):
        return [re.sub(r"\s+", "", line).replace("{,}", ".").replace(",", ".")
                for line in patch.get("solution_lines") or []]

    return scheme(original) != scheme(reintroduced) or working(original) != working(reintroduced)


def saved_version(row: dict) -> dict:
    patch = row["proposed_patch"]
    return {
        "correction_id": row["id"],
        "question_text": patch.get("question_text"),
        "solution_lines": patch.get("solution_lines") or [],
        "marking_lines": [point["source"] for point in patch["mark_points"]],
    }


def find_review_history_conflicts(structure: dict, corrections: list[dict]) -> list[dict]:
    rows = {row["id"]: row for row in corrections if row.get("confirmation_status") == "confirmed"}
    conflicts = []
    for question in structure.get("questions", []):
        target = occurrence(question)
        if any(target[key] is None for key in ("source_page", "source_block_index", "source_character_offset")):
            continue
        if sum(occurrence(q) == target for q in structure["questions"]) != 1:
            continue
        later = rows.get((question.get("correction_overlay") or {}).get("correction_id"))
        if not later or not _covers(later, target, GUIDELINE_REVIEW):
            continue
        earlier = max(
            (row for row in rows.values() if competing_pair(row, later, target)),
            key=lambda row: (row["confirmed_at"], row["id"]),
            default=None,
        )
        if earlier:
            conflicts.append({**target, "earlier": saved_version(earlier), "later": saved_version(later)})
    return conflicts
