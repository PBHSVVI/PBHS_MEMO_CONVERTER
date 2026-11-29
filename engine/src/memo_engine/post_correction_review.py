"""Reconcile source observations with confirmed working for the same occurrence."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from .mathematical_consistency import check_expression
from .review_history import GUIDELINE_REVIEW, HISTORY_CATEGORY, SOURCE_DECISION, find_review_history_conflicts


def _compact_math(text: str) -> str:
    text = re.sub(r"\\(sigma|cup|cap|%)(?:\{\})?", r"\1", text)
    return re.sub(r"\s+", "", text.strip("$= ")).replace(",", ".").replace("−", "-")


def _interval_values(text: str) -> tuple | None:
    match = re.fullmatch(r"\(([0-9.+-]+);([0-9.+-]+)\)", _compact_math(text))
    if not match:
        return None
    values = tuple(check_expression(part)[1] for part in match.groups())
    return values if None not in values else None


def _covered_working(text: str, lines: list[str]) -> bool:
    compact = _compact_math(text)
    saved = [_compact_math(line) for line in lines]
    if compact in saved or (compact == "sigma" and any(
        re.fullmatch(r"sigma=[+-]?\d+(?:\.\d+)?", line) for line in saved
    )):
        return True
    interval = _interval_values(text)
    if interval is not None and any(_interval_values(line) == interval for line in lines):
        return True
    counts = re.fullmatch(r"(\d+)(?:…|\.{3})(\1/\d+=\d+(?:\.\d+)?%)", compact)
    return bool(counts and counts[2] in saved and check_expression(counts[2])[0]["status"] == "checked_pass")


def _covered_union(text: str, amendment: str, observations: list[dict]) -> bool:
    ratio = r"(\d+/\d+)"
    amendment_match = re.fullmatch(r"P\(([A-Z]) or ([A-Z])\)\s*=\s*" + ratio, amendment)
    if not amendment_match:
        return False
    a, b, union = map(re.escape, amendment_match.groups())
    intersection = rf"P\({a}∩{b}\)"
    work = re.fullmatch(
        rf"P\({a}∪{b}\)=P\({a}\)\+P\({b}\)-{intersection};{union}={ratio}\+{ratio}-{intersection}",
        _compact_math(text),
    )
    if not work:
        return False
    lhs = rf"P({amendment_match[1]}∩{amendment_match[2]})={work[1]}+{work[2]}-{amendment_match[3]}="
    return any(row.get("kind") == "answer" and _compact_math(row.get("transcription") or "").startswith(lhs)
               for row in observations)


def _saved_marking(question: dict) -> bool:
    points = question.get("mark_points") or []
    return bool(points) and all(
        point.get("notation") in {"teacher_scheme_confirmed", "teacher_semantic_confirmed"}
        for point in points
    )


def _review(question: dict, kind: str, message: str, **details: Any) -> dict:
    return {
        "level": "amber",
        "category": "post_correction_source_decision",
        "affected_id": question["question_id"],
        "message": message,
        "suggestions": [{
            "source_page": question.get("source_page"),
            "source_block_index": question.get("source_block_index"),
            "source_character_offset": question.get("source_character_offset"),
            "source_question_id": question.get("source_question_id") or question["question_id"],
            "teacher_decision": kind,
            **details,
        }],
    }


def _probability_prompt(question: dict, children: list[dict], normalized: dict) -> dict | None:
    if not any(
        (child.get("reference_verification") or {}).get("decision") == "source_issue"
        and (child.get("content_override") or {}).get("question_text")
        for child in children
    ):
        return None
    line = question.get("source_line") or ""
    prompt = re.fullmatch(
        r"\d+(?:\.\d+)+\s+(Use your Venn diagram to determine the probability that) "
        r"if a (girl|boy) is chosen at random, (?:she|he) will like",
        line,
        re.I,
    )
    pages = normalized.get("content", {}).get("pages", [])
    source = next((page.get("effective_text") or "" for page in pages
                   if page.get("page") == question.get("source_page")), "")
    survey = re.findall(r"\bsurvey answered by \d+ (boys|girls)\b", source, re.I)
    if not prompt or len(survey) != 1 or survey[0].lower() == prompt[2].lower() + "s":
        return None
    if not re.search(re.escape(line) + r"\s+watching:", source, re.I):
        return None
    override = (question.get("content_override") or {}).get("question_text") or ""
    if override and not re.search(rf"\b{prompt[2]}\b", override, re.I):
        return None
    proposed = f"{prompt[1]} a randomly chosen {survey[0].lower()[:-1]} likes watching:"
    return _review(
        question, "shared_probability_prompt",
        "The survey and the shared probability question refer to different groups. Confirm which group the question is about.",
        question_text=proposed, original_prompt=line.split(" ", 1)[1] + " watching:",
        scope="shared question wording; both subquestions and their marks stay as saved",
    )


def reconcile_post_correction_review(structure: dict, normalized: dict, corrections: list[dict] | None = None) -> None:
    """Retain raw observations and record why redundant cards were retired."""
    questions = defaultdict(list)
    for question in structure.get("questions", []):
        questions[question["question_id"]].append(question)

    corrections = corrections or []
    confirmed = {row["id"]: row["proposed_patch"] for row in corrections
                 if row.get("confirmation_status") == "confirmed" and isinstance(row.get("proposed_patch"), dict)}
    conflicts = find_review_history_conflicts(structure, corrections)
    conflict_ids = {member["target_id"] for member in conflicts}
    handled_source = set()
    resolved_source = set()
    reviews: dict[str, dict] = {}
    covered = list(structure.get("post_correction_review_audit") or [])
    kept: list[dict] = []
    for question_id, occurrences in questions.items():
        if len(occurrences) != 1:
            continue
        question = occurrences[0]
        overlay = question.get("correction_overlay") or {}
        if overlay.get("operation") != "replace_item_content" or not _saved_marking(question):
            continue
        correction_id = overlay.get("correction_id")
        if (question.get("post_correction_history_resolution") or {}).get("correction_id") == correction_id:
            resolved_source.add(question_id)
        if (confirmed.get(correction_id, {}).get("category") == SOURCE_DECISION
                or question_id in conflict_ids or question_id in resolved_source):
            handled_source.add(question_id)
        override = question.get("content_override") or {}
        lines = override.get("solution_lines") or []
        unconfirmed = (question.get("marking_interpretation") or {}).get("unconfirmed") or []
        observations = question.get("visual_evidence") or []
        ca = next((point for point in unconfirmed if point.get("category") == "ambiguous"
                   and re.fullmatch(r"C\.?A\.?", str(point.get("allocation_quote") or ""), re.I)), None)
        if ca and lines and question_id not in conflict_ids | resolved_source and not any(
            point.get("code") == "CA" for point in question["mark_points"]
        ):
            crop = next((row.get("rendered_asset_ref") for row in observations
                         if re.fullmatch(r"C\.?A\.?", row.get("transcription") or "", re.I)), None)
            reviews[question_id] = _review(
                question, "consistent_accuracy",
                "The source shows CA. Choose which marking point earns it and what earlier work it follows.",
                saved_working=lines, saved_marking=question["teacher_marking_text"], rendered_asset_ref=crop,
            )
        prompt = override.get("question_text") or question.get("source_line") or ""
        requested = re.search(r"\busing ([A-Z]) and ([A-Z]) as your variables\b", prompt)
        if requested and len(lines) == 1 and question_id not in conflict_ids | resolved_source:
            written = re.fullmatch(r"y\s*=\s*([+-]?\d+[,.]\d+)\s*x\s*([+-]\s*\d+[,.]\d+)", lines[0], re.I)
            if written and set(requested.groups()) != {"X", "Y"}:
                # The source lists variables in predictor, response order only if
                # the later prediction prompt independently establishes that order.
                parent = question_id.rpartition(".")[0]
                prediction = next((group[0] for other_id, group in questions.items()
                                   if len(group) == 1 and other_id != question_id
                                   and other_id.rpartition(".")[0] == parent
                                   and re.search(r"\bpractical\b[\s\S]+\btheory\b",
                                                 group[0].get("source_preview") or group[0].get("source_line") or "", re.I)), None)
                if requested.groups() == ("T", "P") and prediction:
                    alternate = f"P = {written[1]}T {written[2][0]} {written[2][1:].strip()}"
                else:
                    alternate = None
                reviews[question_id] = _review(
                    question, "regression_variables",
                    f"The question asks for {requested[1]} and {requested[2]}. The saved working still uses x and y.",
                    saved_working=lines, saved_marking=question["teacher_marking_text"],
                    solution_lines=[alternate] if alternate else [],
                    rendered_asset_ref=next((row.get("rendered_asset_ref") for row in observations
                                             if row.get("kind") == "answer"), None),
                )

    for question_id, occurrences in questions.items():
        if len(occurrences) == 1:
            children = [group[0] for key, group in questions.items()
                        if len(group) == 1 and key.rpartition(".")[0] == question_id
                        and group[0].get("source_page") == occurrences[0].get("source_page")
                        and group[0].get("source_block_index") == occurrences[0].get("source_block_index")]
            prompt_review = _probability_prompt(occurrences[0], children, normalized)
            if prompt_review:
                reviews[question_id] = prompt_review

    for issue in structure["exceptions"]:
        if issue.get("category") in {SOURCE_DECISION, HISTORY_CATEGORY}:
            continue
        occurrences = questions.get(issue.get("affected_id"), [])
        if issue.get("category") == GUIDELINE_REVIEW and issue.get("affected_id") in handled_source:
            question = occurrences[0]
            hints = issue.get("suggestions") or []
            source_key = f"{question.get('source_question_id') or question['question_id']}@{question.get('source_page')}:{question.get('source_character_offset')}"
            if hints and all(h.get("guideline_verification") and h.get("source_occurrence") == source_key
                             and h.get("source_block_index") == question.get("source_block_index")
                             and not h.get("solution_role_review_ids")
                             and not h.get("guideline_math_conflict_only") for h in hints):
                record = {"affected_id": question["question_id"], "category": issue["category"],
                          "reason": "superseded_source_review", "suggestions": hints}
                if record not in covered:
                    covered.append(record)
                continue
        if (issue.get("category") not in {"visual_evidence_uncertain", "visual_math_notation_uncertain"}
                or len(occurrences) != 1 or len(issue.get("suggestions") or []) != 1):
            kept.append(issue)
            continue
        question = occurrences[0]
        override = question.get("content_override") or {}
        overlay = question.get("correction_overlay") or {}
        if overlay.get("operation") != "replace_item_content" or not _saved_marking(question):
            kept.append(issue)
            continue
        observations = question.get("visual_evidence") or []
        hint = issue["suggestions"][0]
        reading = hint.get("transcription") or ""
        matching = [
            row for row in observations if hint.get("rendered_asset_ref")
            and all(row.get(key) == hint.get(key) for key in ("page", "rendered_asset_ref", "transcription"))
        ]
        if len(matching) != 1:
            kept.append(issue)
            continue
        kind = matching[0].get("kind")
        review = reviews.get(question["question_id"], {}).get("suggestions", [{}])[0].get("teacher_decision")
        lines = override.get("solution_lines") or []
        reason = None
        if kind == "answer_working" and (_covered_working(reading, lines) or
                                       _covered_union(reading, override.get("question_text") or "", observations)):
            reason = "covered_by_confirmed_working"
        elif kind == "tick" and re.fullmatch(r"(?:\w+ )?red check\s?marks", reading, re.I) and lines:
            reason = "confirmed_allocation_for_same_ticks"
        elif (
            review == "consistent_accuracy" or question["question_id"] in conflict_ids | resolved_source
            or any(point.get("code") == "CA" for point in question["mark_points"])
        ) and (
            (kind == "marking_note" and re.fullmatch(r"C\.?A\.?", reading, re.I))
            or (kind == "other_visible_annotation" and reading == "a/b")
        ):
            reason = "included_in_source_marking_decision"
        elif (kind == "teacher_comment" and reading == "st line"
              and "regression line" in (question.get("source_line") or "").lower() and lines):
            reason = "no_additional_marking_instruction_in_regression_note"
        elif (kind == "marking_note" and "lettering is unclear" in reading and
              any(_covered_union(row.get("transcription") or "", override.get("question_text") or "", observations)
                  for row in observations if row.get("kind") == "answer_working") and
              not re.search(r"\bCA\b|\d|deduct|penalt|withhold", reading, re.I)):
            reason = "unclear_note_without_separate_instruction_in_confirmed_union_scheme"
        if reason:
            record = {"affected_id": question["question_id"], "correction_id": overlay["correction_id"],
                      "category": issue["category"], "reason": reason, **hint}
            if record not in covered:
                covered.append(record)
        else:
            kept.append(issue)
    structure["exceptions"] = kept + list(reviews.values())
    if conflicts:
        structure["exceptions"].append({
            "level": "amber", "category": HISTORY_CATEGORY, "affected_id": conflicts[0]["target_id"],
            "message": "Older review suggestions were offered again after you had answered these questions. Choose which saved versions to use.",
            "suggestions": [{"members": conflicts}],
        })
    if covered:
        structure["post_correction_review_audit"] = covered
