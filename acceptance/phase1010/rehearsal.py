"""Replay a private worker archive through ordinary, isolated teacher review."""

import base64
import copy
import hashlib
import io
import json
import zipfile

from engine.src.memo_engine.luna_conversion import (
    SOURCE_ADMISSION_ARTIFACT, SourceGuidelineConverter, _exception, _figure_expected, _project_guideline, _review_assets,
)
from engine.src.memo_engine.openai_credit import BUCKET
from engine.src.memo_engine.primary_guideline import source_packet
from engine.src.memo_engine.simple_guideline import compile_guideline, evaluate


class SavedReviewConverter(SourceGuidelineConverter):
    def __init__(self, db, trial, job_id, run):
        if run != "46464609592":
            raise ValueError("Only the frozen autonomous first pass is approved for this rehearsal")
        self.job_id, self.trial = job_id, trial
        prefix = f"{trial.owner_id}/phase108-comparisons/{run}"
        envelope = db.download_json(BUCKET, f"{prefix}/phase109-comparison.json")
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(envelope["zip_base64"], validate=True))) as archive:
            self.saved = json.loads(archive.read("source-guidelines/admission.json"))
            prior = json.loads(archive.read("normalized.json"))
            self.verdicts, self.figures = {}, {}
            for name in archive.namelist():
                if name.startswith("provider/") and name.endswith("-verification.json"):
                    self.verdicts.update(json.loads(archive.read(name))["response"])
                if name.startswith("provider/") and name.endswith("-primary.json"):
                    self.figures.update({qid: row["figure_bounds"] for qid, row in json.loads(archive.read(name))["response"].items()})
        if prior["source"]["sha256"] != trial.source_sha256 or len(self.saved) != 36:
            raise ValueError("Saved browser evidence is outside the source-bound scope")

    def convert(self, structure, normalized, visual, *, load_crop, load, save, source, store_crop):
        if hashlib.sha256(source).hexdigest() != self.trial.source_sha256:
            raise ValueError("The uploaded source differs from the saved response")
        applies = copy.deepcopy(structure)
        assets = {str(asset["question_refs"][0]): asset for asset in visual["assets"] if len(asset.get("question_refs", [])) == 1}
        results = {}
        for index, q in enumerate(applies["questions"]):
            qid = str(q["question_id"])
            if qid not in self.saved:
                if q.get("context_only") and qid in assets and _figure_expected(q):
                    asset = assets[qid]
                    _review_assets(q, asset, applies["questions"], source, store_crop)
                    applies["exceptions"].append(_exception(q, asset, {"primary": {"decision": "insufficient", "explanation": "", "routes": []},
                        "moderation": {"decision": "insufficient", "explanation": "Select the shared original graph."}}))
                continue
            row = self.saved[qid]
            packet, _, asset = source_packet(q, structure, normalized, visual, load_crop(q["source_region_asset"]), all_preceding=True)
            if row["source_sha256"] != packet["crop_sha256"]:
                raise ValueError("A saved proposal does not identify the exact current source region")
            if row["admitted"]:
                outcome = row
            else:
                review = row["moderation"]
                def verify(candidate):
                    revision = review.get("revision")
                    earlier, _ = compile_guideline(revision, packet) if revision else (None, [])
                    return self.verdicts.get(qid) if candidate == earlier else None

                outcome = evaluate(row["primary"], lambda _: review, verify, packet)
            bounds = self.figures.get(qid)
            if outcome.get("guideline") and (row["admitted"] or bounds is None and not _figure_expected(q)):
                applies["questions"][index] = _project_guideline(q, packet, asset, outcome, bounds)
                results[qid] = {**outcome, "admitted": True}
            else:
                if _figure_expected(q) or bounds is not None:
                    _review_assets(q, asset, applies["questions"], source, store_crop)
                q.update(mark_points=[], computed_shorthand_marks=0)
                applies["exceptions"].append(_exception(q, asset, outcome))
                results[qid] = {**outcome, "admitted": False}
        if len(results) != 36:
            raise ValueError("The saved review criteria did not cover all scored source items")
        save(SOURCE_ADMISSION_ARTIFACT, results)
        return applies, results
