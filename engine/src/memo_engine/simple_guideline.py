"""Source-grounded teacher authoring and independent item moderation."""

from __future__ import annotations

import copy
import re

from jsonschema import Draft202012Validator

from .guideline_editor import _notation_key
from .math_notation import normalize_visual_math
from .mathematical_consistency import CHECKED_FAIL, check_expression, check_numeric_assignments
from .primary_guideline import NULL_TEXT, TEXT, _arr, _enum, _obj, fingerprint


VERSION = "readable-source-guideline-v1"
MAX_GUIDELINE_BYTES = 20_000
SUBSTITUTION_LABEL = _notation_key("substitution")
CHECKS = ("working_correct", "source_method_preserved", "award_codes_and_total_correct",
          "distinct_awards_linked_to_working", "conditions_preserved", "alternatives_preserved")

AUTHOR = """Act as an experienced South African FET Mathematics teacher and DBE/GDE memorandum
moderator. Read the original source crop. Write the marking guideline you would put in front of
a colleague. Work all the way to the final answer using the original method. Keep each original
alternative route complete and repeat shared working where it helps the reader. The supplied GOLD
examples show how to write the guideline, not what to answer here.

Use one mathematical display per working line, in ordinary LaTeX without display delimiters.
Keep textual explanations separate. Under the relevant working line put each distinct one-mark
award and a concise criterion for what earns it. Multiple different awards may sit under one
source line. Follow printed annotation codes and counts, including repeated A or CA. Do not
substitute a method mark for a printed accuracy mark. Bind CA to the actual earlier result or
operation, inside this item or in the supplied preceding question. Keep conditional deductions and
source notes explicit. CA permits a valid consequential result from an earlier error. Each complete
route must use the printed allocation. Existing recognition text can help locate evidence, but
the image and valid mathematics take precedence over an erroneous reading.

Use teacher_decision only for a real source contradiction or discretionary marking choice.
Explain exactly what must be decided. Use insufficient for unreadable or missing evidence. Do
not seek a teacher decision for ordinary formatting, a standard marking convention, or a
transcription that can be resolved from the pixels and preceding mathematical context."""

MODERATOR = """Independently read the original crop and preceding mathematical context before
assessing the proposed memorandum. Check the actual arithmetic, algebra, visible final answer,
source method, every printed marking code and allocation, distinct award conditions, consequential
accuracy and separate complete alternative routes. A technical formatting or transport issue is
not a mathematical error. If possible correct the draft directly against the original source and
return a complete readable guideline. State what changed and why. If the draft is already
correct, return approved. Reserve teacher_decision for a genuinely unresolved source or marking
choice, with a precise explanation. Do not change the allocation or invent source annotations."""

VERIFY = """Read the original source crop and preceding context independently. Verify the revised
marking guideline supplied here, including the actual mathematical working, each explicit award,
distinct conditions, consequential accuracy, printed total and complete alternative routes. Do
not draft a replacement. Return approved only if all of these can be verified from the evidence.
If any substantive uncertainty remains, explain it precisely."""


_ALTERNATIVE_LABEL = re.compile(r"(?i)\b(?:or|alternative|another|optional|instead)\b")


def _source_routes(routes, allocation):
    """Combine an explicitly continued equality, without merging alternatives."""
    if len(routes) == 2 and routes[1]["lines"] and routes[0]["lines"]:
        left, right = routes
        first = right["lines"][0]
        lines = left["lines"] + right["lines"]
        if ((first["latex"] or first["text"]).lstrip().startswith("=")
                and "=" in (left["lines"][-1]["latex"] or "")
                and not _ALTERNATIVE_LABEL.search(right["heading"])
                and not _ALTERNATIVE_LABEL.match(first["text"].strip())
                and all(any(line["awards"] for line in part["lines"]) for part in routes)
                and sum(len(line["awards"]) for line in lines) == allocation):
            return [{**left, "lines": lines}]
    return routes


def guideline_schema():
    award = _obj(
        code=_enum("M", "A", "CA", "F", "S", "R", "AO", "SF"), criterion=TEXT,
        condition=TEXT, from_questions=_arr(TEXT, 8), source_note=TEXT,
    )
    line = _obj(text=TEXT, latex=NULL_TEXT, awards=_arr(award, 8))
    route = _obj(heading=TEXT, lines=_arr(line, 24))
    return _obj(decision=_enum("complete", "teacher_decision", "insufficient"),
                explanation=TEXT, source_notes=_arr(TEXT, 16), routes=_arr(route, 4))


def review_schema(*, correction=True):
    fields = {
        "decision": _enum(*(["approved", "corrected", "teacher_decision", "insufficient"]
                            if correction else ["approved", "teacher_decision", "insufficient", "rejected"])),
        "explanation": TEXT,
        **{name: {"type": "boolean"} for name in CHECKS},
    }
    if correction:
        fields["revision"] = {"anyOf": [guideline_schema(), {"type": "null"}]}
    return _obj(**fields)


def display_latex(value):
    if not value:
        return None
    value = value.strip().removeprefix(r"\(").removesuffix(r"\)").strip("$").strip()
    # A TeX control word ends at the next non-letter, including a digit.
    aliases = {"dfrac": "frac", "tfrac": "frac", "longrightarrow": "to",
               "ne": "neq", "le": "leq", "ge": "geq"}
    value = re.sub(r"\\(dfrac|tfrac|longrightarrow|ne|le|ge)(?![A-Za-z])",
                   lambda match: "\\" + aliases[match[1]], value)
    value = re.sub(r"\\(?:displaystyle|textstyle|quad|qquad)(?![A-Za-z])", " ", value)
    value = re.sub(r"\\mathbb\s*\{\s*R\s*\}", "ℝ", value)
    value = re.sub(r"\\[,;:!]", " ", value)
    value = re.sub(r"\\(?:Bigg|bigg|Big|big)(?:l|r)?(?=[()\[\]\\])", "", value)
    normalized, error = normalize_visual_math(value)
    return normalized if normalized and not error else None


def _distinct_substitution_targets(lines):
    """Distinguish identically worded ticks only when every function target is unique."""
    by_code = {}
    for line in lines:
        latex = line["latex"] or ""
        match = re.match(r"^\s*([a-zA-Z])\s*(?:\\left\s*)?\([^()]+\)\s*=", latex)
        for award in line["awards"]:
            if _notation_key(award["criterion"]) == SUBSTITUTION_LABEL:
                by_code.setdefault(award["code"], []).append(match[1] if match else None)
    return {code for code, targets in by_code.items()
            if len(targets) > 1 and None not in targets and len(set(targets)) == len(targets)}


def compile_guideline(draft, packet):
    """Derive evidence IDs and award rows from the teacher-readable line structure."""
    if not Draft202012Validator(guideline_schema()).is_valid(draft):
        return None, ["guideline_schema_invalid"]
    if draft["decision"] != "complete":
        return None, [draft["decision"]]
    issues = set()
    if not draft["routes"]:
        return None, ["no_complete_method"]
    context = {str(item["question"]) for item in packet["prior_family_context"]}
    routes = []
    for route in _source_routes(draft["routes"], packet["allocation"]):
        working = []
        awards = set()
        count = 0
        separate_targets = _distinct_substitution_targets(route["lines"])
        for line in route["lines"]:
            latex = display_latex(line["latex"])
            if not line["text"].strip() and not latex:
                issues.add("empty_working")
            if line["latex"] and not latex:
                issues.add("unsupported_mathematical_notation")
            if latex and check_expression(latex)[0]["status"] == CHECKED_FAIL:
                issues.add("mathematical_contradiction")
            line_awards = []
            for award in line["awards"]:
                key = award["code"], _notation_key(award["criterion"])
                if key[0] in separate_targets and key[1] == SUBSTITUTION_LABEL:
                    # The anchored raw display was checked for a simple named function above.
                    target = line["latex"].lstrip()[0]
                    award = {**award, "criterion": f"substitution into {target}"}
                    key = award["code"], _notation_key(award["criterion"])
                if not key[1] or key in awards:
                    issues.add("empty_or_duplicate_award")
                awards.add(key)
                # The author can name this item when describing a local
                # follow-through. Only CA links to earlier items are external.
                dependencies = list(dict.fromkeys(
                    q for q in award["from_questions"] if q != packet["question"]
                )) if award["code"] == "CA" else []
                if set(dependencies) - context:
                    issues.add("ca_question_outside_source_context")
                if award["code"] == "CA" and not award["condition"].strip():
                    issues.add("missing_ca_basis")
                if award["code"] in {"AO", "SF"} and not re.match(
                    rf"(?i)^\s*(?:\d+\s*)?{award['code']}\b", award["source_note"],
                ):
                    issues.add("source_only_code_without_explicit_note")
                count += 1
                line_awards.append({**award, "from_questions": dependencies})
            working.append({**line, "text": line["text"].strip() or latex or "", "latex": latex, "awards": line_awards})
        if not working or count != packet["allocation"]:
            issues.add("route_marks_differ_from_print")
        if any(not check["passed"] for check in check_numeric_assignments([line["latex"] or "" for line in working])):
            issues.add("mathematical_contradiction")
        routes.append({**route, "lines": working})
    if len({tuple(_notation_key(line["text"]) for line in route["lines"]) for route in routes}) != len(routes):
        issues.add("duplicate_alternative_method")
    return ({**draft, "routes": routes} if not issues else None), sorted(issues)


def verification_candidate(draft, review, packet):
    """Use the source draft as the verification target if a revision breaks exact arithmetic."""
    guideline, issues = compile_guideline(review["revision"] or draft, packet)
    if review["revision"] is not None and "mathematical_contradiction" in issues:
        primary, invalid = compile_guideline(draft, packet)
        if not invalid and any(
            check["passed"] for route in primary["routes"]
            for check in check_numeric_assignments([line["latex"] or "" for line in route["lines"]])
        ):
            return primary, [], True
    return guideline, issues, False


def evaluate(draft, moderate, verify, packet):
    # The moderator reads the draft and source before any technical admission check.
    review = moderate(draft)
    result = {"primary": draft, "moderation": review, "verification": None, "guideline": None}
    if review["decision"] not in {"approved", "corrected"}:
        return {**result, "issues": [review["decision"]]}
    if (review["decision"] == "corrected") != (review["revision"] is not None):
        return {**result, "issues": ["moderation_revision_missing_or_unexpected"]}
    guideline, issues, retained_primary = verification_candidate(draft, review, packet)
    if issues:
        return {**result, "issues": issues}
    if review["revision"] is not None:
        primary, _ = compile_guideline(draft, packet)
        def content(d):
            return (d["source_notes"], [[(line["latex"] or _notation_key(line["text"]), line["awards"])
                                         for line in route["lines"]] for route in d["routes"]])
        if retained_primary or not primary or content(primary) != content(guideline):
            if retained_primary:
                result["retained_primary"] = "revision_contradicts_calculated_result"
            verdict = verify(guideline)
            if verdict is None:
                return {**result, "issues": ["moderated_revision_waiting_for_independent_verification"]}
            result["verification"] = verdict
            if verdict["decision"] != "approved" or not all(verdict[name] for name in CHECKS):
                return {**result, "issues": ["independent_revision_not_verified"]}
            return {**result, "issues": [], "guideline": guideline}
    if not all(review[name] for name in CHECKS):
        return {**result, "issues": ["moderation_checks_incomplete"]}
    return {**result, "issues": [], "guideline": guideline}


def project(question, packet, guideline, evidence, *, owned_figures=None):
    """Attach source references after independently moderated admission."""
    target = copy.deepcopy(question)
    if (str(target["question_id"]) != packet["question"] or target["printed_marks"] != packet["allocation"]
            or target.get("content_override") or target.get("teacher_marking_text") or target.get("mark_points")):
        raise ValueError("Existing source or teacher marking requires reconciliation")
    if target.get("spatial_visual_groups") and owned_figures is None:
        raise ValueError("The qualification requires verified figure attachment first")
    if owned_figures is not None:
        groups = target.get("spatial_visual_groups") or []
        if any(not group.get("reliable") or group not in owned_figures.values() for group in groups):
            raise ValueError("The source figure is not verified in the owned crop")
    proof = fingerprint(evidence)
    source_ref = {"file_id": "source_1", "page": target["source_page"]}
    target["visual_solution_segments"], target["primary_source_routes"] = [], []
    figure_ids = []
    for index, group in enumerate(target.get("spatial_visual_groups") or []):
        identifier = fingerprint([proof, "figure", index])[:20]
        group["primary_step_id"] = identifier
        group["visual_evidence_ids"] = [*group["visual_evidence_ids"], identifier]
        figure_ids.append(identifier)
    notes = []
    if owned_figures is not None:
        # Source notes are displayed separately from marking criteria and award links.
        for index, note in enumerate(guideline["source_notes"]):
            if not note.strip():
                continue
            identifier = fingerprint([proof, "note", index])[:20]
            notes.append({"text": f"Note — {note.strip()}", "canonical_latex": None,
                          "raw_transcription": note, "source_ref": source_ref,
                          "rendered_asset_ref": target["source_region_asset"], "confidence": 1.0,
                          "interpretation_evidence_id": identifier})
    for route_index, route in enumerate(guideline["routes"]):
        route_ids = list(figure_ids)
        for line_index, line in enumerate(route["lines"]):
            identifier = fingerprint([proof, route_index, line_index])[:20]
            route_ids.append(identifier)
            target["visual_solution_segments"].append({
                "text": line["latex"] or line["text"], "canonical_latex": line["latex"],
                "raw_transcription": line["text"], "source_ref": source_ref,
                "rendered_asset_ref": target["source_region_asset"], "confidence": 1.0,
                "evidence_order": len(target["visual_solution_segments"]), "interpretation_evidence_id": identifier,
            })
            for award_index, award in enumerate(line["awards"]):
                description = award["criterion"]
                if award["condition"]:
                    description += f" ({award['condition']})"
                for source_question in dict.fromkeys(award["from_questions"]):
                    description += f" (CA from {source_question})"
                target["mark_points"].append({
                    "count": 1, "code": award["code"], "descriptor": description, "alternative": route_index,
                    "criterion_id": fingerprint([identifier, award_index])[:20], "notation": "constructed_verified",
                    "verification_id": proof, "source_refs": [source_ref], "source": award["source_note"],
                    "solution_evidence_ids": [identifier],
                    "primary_source_annotations": [award["source_note"]] if award["source_note"] else [],
                })
        if route_index == 0:
            for note in notes:
                target["visual_solution_segments"].append({
                    **note, "evidence_order": len(target["visual_solution_segments"]),
                })
                route_ids.append(note["interpretation_evidence_id"])
        target["primary_source_routes"].append(route_ids)
    target["primary_source_proof"] = {"proposal_digest": proof, "crop_sha256": packet["crop_sha256"],
                                      "moderation_digest": fingerprint(evidence["moderation"])}
    target["computed_shorthand_marks"] = packet["allocation"]
    target["mark_calculation_mode"] = "alternative_max" if len(guideline["routes"]) > 1 else "sum"
    return target
