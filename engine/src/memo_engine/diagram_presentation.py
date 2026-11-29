"""Reconstruct a diagram only when the admitted observation determines it."""

from __future__ import annotations

from fractions import Fraction
from io import BytesIO
import re

from PIL import Image, ImageDraw, ImageFont

_EVENT = r"[A-Z][A-Z0-9]{0,5}'?"
_EDGE = re.compile(rf"P\(({_EVENT})(?:\|({_EVENT}))?\)\s*=\s*(0(?:[.,]\d{{1,6}})?|1(?:[.,]0{{1,6}})?)")
_PERCENT = re.compile(r"(\d{1,3}(?:[.,]\d+)?)\s*%")


def _complement(event: str) -> str:
    return event[:-1] if event.endswith("'") else event + "'"


def verified_binary_tree(group: dict, observations: list[dict]) -> dict | None:
    """Read a complete two-stage probability tree from an owned observation.

    Independent percent labels in the transcription must agree with the six
    explicit conditional probabilities. Missing branches stay in the scan.
    """
    known_ids = set(group.get("visual_evidence_ids") or [])
    relevant = [
        row for row in observations
        if row.get("effective") is not False
        and row.get("association_status") == "owned"
        and row.get("rendered_asset_ref") == group.get("rendered_asset_ref")
    ]
    candidates = [
        row for row in relevant if row.get("evidence_id") in known_ids
        and row.get("kind") == "diagram_entry"
        and (row.get("confidence") or 0) >= 0.9
        and isinstance(row.get("normalized_math"), str)
        and "tree diagram" in str(row.get("transcription") or "").lower()
    ]
    if len(candidates) != 1:
        return None
    row = candidates[0]
    entries = re.split(r",\s*(?=P\()", row["normalized_math"].replace("′", "'").strip())
    matches = [_EDGE.fullmatch(entry) for entry in entries]
    if len(entries) != 6 or any(match is None for match in matches):
        return None
    probabilities: dict[str, dict[str, str]] = {}
    for match in matches:
        event, parent, value = match.groups()
        targets = probabilities.setdefault(parent or "", {})
        if event in targets:
            return None
        targets[event] = value.replace(",", ".")
    root = probabilities.get("", {})
    if len(root) != 2 or set(probabilities) != {"", *root}:
        return None
    if len({frozenset(probabilities[label]) for label in root}) != 1:
        return None
    for targets in probabilities.values():
        if len(targets) != 2 or _complement(next(iter(targets))) not in targets:
            return None
        if sum(Fraction(value) for value in targets.values()) != 1:
            return None
    percentages = {
        Fraction(value.replace(",", "."))
        for value in _PERCENT.findall(str(row.get("transcription") or ""))
    }
    if percentages != {100 * Fraction(value) for targets in probabilities.values() for value in targets.values()}:
        return None
    duplicates = []
    for candidate in relevant:
        text = str(candidate.get("transcription") or "").strip()
        match = _PERCENT.fullmatch(text)
        if match and candidate.get("kind") in {"teacher_comment", "diagram_entry"} and (
            Fraction(match[1].replace(",", ".")) in percentages
        ):
            duplicates.append(candidate["evidence_id"])
    return {"branches": probabilities, "duplicate_visual_evidence_ids": duplicates}


def _percent(value: str) -> str:
    whole, fraction = (value + "00").split(".", 1) if "." in value else (value, "00")
    # Input is a finite decimal between zero and one. Shift it two places
    # without floating-point rounding or changing the displayed value.
    digits = fraction.ljust(2, "0")
    prefix = str(int(whole + digits[:2]))
    tail = digits[2:].rstrip("0")
    return prefix + ("," + tail if tail else "") + "%"


def render_binary_tree(tree: dict) -> bytes:
    branches = tree["branches"]
    root = branches[""]
    image = Image.new("RGB", (1260, 464), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=42)
    for (event, weight), joint in zip(root.items(), [(460, 128), (460, 336)], strict=True):
        start = (58, 232)
        draw.line((start, joint), fill="black", width=4)
        y = (start[1] + joint[1]) / 2
        draw.text((250, y + (34 if joint[1] > start[1] else -36)), _percent(weight),
                  fill="black", font=font, anchor="mm")
        draw.text((joint[0], joint[1] + (35 if joint[1] > start[1] else -35)),
                  event, fill="black", font=font, anchor="mm")
        for (leaf, probability), delta in zip(branches[event].items(), [-66, 66], strict=True):
            end = (1010, joint[1] + delta)
            draw.line((joint, end), fill="black", width=4)
            draw.text((739, joint[1] + delta / 2 + (28 if delta > 0 else -30)),
                      _percent(probability), fill="black", font=font, anchor="mm")
            draw.text((end[0] + 35, end[1]), leaf, fill="black", font=font, anchor="lm")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
