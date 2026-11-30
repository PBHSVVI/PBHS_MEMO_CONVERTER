"""Source-local Luna authoring for the ordinary worker, with independent moderation."""

from __future__ import annotations

import copy
import hashlib
import time
from datetime import UTC, datetime
from itertools import groupby

from .luna_trial import LunaTrialFailure
from .openai_adapter import OpenAIInterpreter
from .openai_credit import BUCKET, PBHS_URL
from .primary_guideline import _arr, _obj, fingerprint, packed, source_packet
from .rolling_credit import Phase107CreditRPC, RollingRequestLedger
from .semantic import build_semantic_plan
from .simple_guideline import AUTHOR, MODERATOR, VERIFY, evaluate, guideline_schema, project, review_schema
from .visual_evidence import spatial_visual_groups


SOURCE_CONVERSION_VERSION = "source-memo-guidelines-v1"
SOURCE_ADMISSION_ARTIFACT = "admission-v2"
CONVERTER_ISSUE = "source_guideline_unverified"
TEACHER_DECISION = "source_marking_clarification"
MAX_GROUP_ITEMS = 12
COMMON = """Convert the teacher's existing mathematics, method, working, marking ticks,
conditional awards and alternatives. Treat the images as the original evidence and OCR as a locator.
Never add a requirement to a marking tick. Check precisely where every tick is drawn and distinguish
two marks linked to different operations from a single tick sitting between two related lines.
An unlabelled tick needs a concise description of the original requirement. Use M, A, CA or F in
ordinary algebra and arithmetic. S and R are for geometry statement and reason only. Preserve explicit
CA and compare it with the corresponding earlier operation, not the model answer. Keep brief editorial
descriptors (e.g. 'substitution into f', 'substitution into g', 'equating', 'factors'). For review, write
the same mathematics in readable plain text as well as LaTeX. Internal analysis
belongs in explanation. Consider the complete question family and the teacher's actual method, not
curriculum compliance, cognitive level, alternative methods of your own, or difficulty. If the source
genuinely requires a teacher decision, specify the ambiguity and retain the best source-backed
complete working and the proposed marking criteria for the teacher to review. If the source contains
a figure used as an answer, specify its complete bounds in that item's image. The bounds are fractions
of the image expressed as integers from 0 to 1000, ordered left, top, right, bottom. Include labels and
annotations that express mathematical working; exclude question text and unrelated handwriting."""


def source_group_key(job, digest, number):
    return fingerprint([SOURCE_CONVERSION_VERSION, job, digest, number])


def _group_questions(questions):
    grouped = []
    for _, family in groupby(questions, key=lambda q: str(q["question_id"]).split(".")[0]):
        members = list(family)
        for start in range(0, len(members), MAX_GROUP_ITEMS):
            chunk = members[start:start + MAX_GROUP_ITEMS]
            if grouped and len(grouped[-1]) + len(chunk) <= MAX_GROUP_ITEMS:
                grouped[-1].extend(chunk)
            else:
                grouped.append(chunk)
    return grouped


def _admission_packet(qid, packets):
    packet = packets[qid]
    available = {str(row["question"]) for row in packet["prior_family_context"]}
    current = tuple(map(int, qid.split(".")))
    # Earlier same-family crops in this request are evidence too. They can
    # precede the short context summary already included in the item packet.
    preceding = [
        {"question": earlier} for earlier in packets
        if earlier not in available and earlier.split(".")[0] == qid.split(".")[0]
        and tuple(map(int, earlier.split("."))) < current
    ]
    return {**packet, "prior_family_context": [*packet["prior_family_context"], *preceding]}


def _schemas(ids):
    figure = {"anyOf": [{"type": "null"}, {**_arr({"type": "integer", "minimum": 0, "maximum": 1000}, 4), "minItems": 4}]}
    checked_figure = {"type": "boolean"}
    return {
        "primary": _obj(**{qid: _obj(guideline=guideline_schema(), figure_bounds=figure) for qid in ids}),
        "moderation": _obj(**{qid: _obj(review=review_schema(), figure_verified=checked_figure,
                                        corrected_figure_bounds=figure) for qid in ids}),
        "verification": _obj(**{qid: _obj(review=review_schema(correction=False), figure_verified=checked_figure)
                                  for qid in ids}),
    }


def _figure_decision(draft, review, verify):
    corrected = review["corrected_figure_bounds"]
    if corrected is None:
        return draft["figure_bounds"], review["figure_verified"]
    # The second independent check sees and approves these exact revised bounds.
    verdict = verify()
    return corrected, verdict["review"]["decision"] == "approved" and verdict["figure_verified"]


def _figure(asset, qid, bounds):
    if bounds is None:
        return []
    x0, y0, x1, y1 = asset["render_bbox"]
    left, top, right, bottom = bounds
    if not (0 <= left < right <= 1000 and 0 <= top < bottom <= 1000):
        raise ValueError("The independently checked figure bounds are outside the crop")
    rect = [x0 + k/1000 * (x1-x0) if i % 2 == 0 else y0 + k/1000 * (y1-y0)
            for i, k in enumerate(bounds)]
    groups = spatial_visual_groups([{
        "question_ref": qid, "owned_question_ref": qid, "page": asset["page"],
        "kind": "diagram_entry", "association_status": "owned", "rendered_asset_ref": asset["path"],
        "source_page_bbox": rect, "effective": True, "confidence": 1.0,
        "provider": "openai", "transcription": "Original answer diagram",
    }], [asset])
    if len(groups) != 1 or not groups[0]["reliable"]:
        raise ValueError("The diagram failed source ownership and geometry validation")
    return groups


def _exception(question, asset, result):
    primary, moderator = result["primary"], result["moderation"]
    teacher = (primary["decision"] == moderator["decision"] == "teacher_decision"
               and bool(primary["explanation"].strip()) and bool(moderator["explanation"].strip())
               and bool(primary["routes"]))
    suggestion = {
        "rendered_asset_ref": asset["path"], "source_page": asset["page"],
        "source_block_index": question.get("source_block_index"),
    }
    if teacher:
        suggestion["clarification"] = {
            "reason": moderator["explanation"], "recommendation": primary["explanation"],
            "routes": primary["routes"],
        }
    return {"category": TEACHER_DECISION if teacher else CONVERTER_ISSUE,
            "level": "amber" if teacher else "red", "affected_id": question["question_id"],
            "message": "Confirm the marking intention shown in the source." if teacher else
                       "Some working still needs a conversion check. Your source and saved decisions are available.",
            "suggestions": [suggestion]}


class SourceGuidelineConverter:
    def __init__(self, *, job_id, trial, credit_db, env, examples):
        if credit_db.base != PBHS_URL or len(packed(examples).encode()) > 12_000:
            raise ValueError("Invalid scoped source conversion configuration")
        self.job_id, self.trial, self.db, self.env, self.examples = job_id, trial, credit_db, env, examples

    def require_source(self, job, source):
        self.trial.require_active(datetime.now(UTC))
        if (job["id"] != self.job_id or job["source_filename"] != self.trial.source_name
                or not self.trial.matches_filing(job) or source["sha256"] != self.trial.source_sha256):
            raise LunaTrialFailure("LUNA_TRIAL_SOURCE_MISMATCH", "The source differs from the authorised conversion.")

    def _ask(self, *, key, stage, prompt, schema, images, save):
        self.trial.require_active(datetime.now(UTC))
        identity = fingerprint([SOURCE_CONVERSION_VERSION, key, stage, prompt, schema,
                                [hashlib.sha256(data).hexdigest() for data, _ in images]])
        ledger = RollingRequestLedger(Phase107CreditRPC(self.db, self.env["MEMO_PHASE107_WORKER_TOKEN"]),
            job=self.job_id, source_digest=self.trial.source_sha256, item=key, purpose=stage, request_digest=identity,
            persist_receipt=lambda receipt: save(f"{key}-{stage}-receipt", receipt))
        env = {**self.env, "MEMO_LUNA_BOUND_JOB": self.job_id, "SUPABASE_URL": self.db.base}
        response = OpenAIInterpreter(ledger, env, job_id=self.job_id).source_guidelines(
            stage, prompt, schema, images, deadline=time.monotonic()+155,
        )
        return response.value

    def convert(self, structure, normalized, visual, *, load_crop, load, save):
        scored = [q for q in structure["questions"] if not q.get("context_only") and q.get("printed_marks")]
        groups = _group_questions(scored)
        if not 1 <= len(groups) <= 5:
            raise LunaTrialFailure("LUNA_SOURCE_SCOPE_UNSUPPORTED", "The source needs a different approved conversion scope.")
        result = copy.deepcopy(structure)
        projected, records = {}, {}
        for number, group in enumerate(groups, 1):
            key = source_group_key(self.job_id, self.trial.source_sha256, number)
            packets, images, question_assets = {}, [], {}
            for q in group:
                ref, qid = q["source_region_asset"], str(q["question_id"])
                image = load_crop(ref)
                packet, _, asset = source_packet(q, structure, normalized, visual, image)
                question_assets[qid] = asset
                packet.pop("recognition_hints")
                packets[qid] = {**packet, "image_number": len(images)+1}
                images.append((image, asset["mime_type"]))
            # Include exact shared parent crops alongside the focused answer fields.
            contexts = []
            for asset in visual["assets"]:
                if not any(any(qid.startswith(str(parent)+".") for qid in packets)
                           for parent in asset.get("question_refs", [])):
                    continue
                refs = [parent for parent in asset["question_refs"] if parent not in packets]
                if not refs or len(images) >= 20:
                    continue
                image = load_crop(asset["path"])
                if hashlib.sha256(image).hexdigest() != asset["sha256"]:
                    raise ValueError("The source context image differs from its bound crop")
                images.append((image, asset["mime_type"]))
                contexts.append({"image_number": len(images), "context_for": refs})
            images = tuple(images)
            schemas = _schemas(packets)
            prompt = f"{COMMON}\nQuestion crops in image order\n{packed(packets)}\nShared context images\n{packed(contexts)}"
            original_prompt = f"{prompt}\n{AUTHOR}\nExamples of presentation only\n{packed(self.examples)}"
            identity = fingerprint([key, original_prompt, schemas, [hashlib.sha256(image).hexdigest() for image, _ in images]])

            def checked(stage, instructions):
                checkpoint = f"{key}-{stage}"
                saved = load(checkpoint)
                digest = fingerprint([identity, stage, instructions])
                if saved:
                    if saved["identity"] != digest:
                        raise ValueError("Saved source interpretation does not match this question group")
                    return saved["response"]
                response = self._ask(key=key, stage=stage, prompt=instructions, schema=schemas[stage], images=images, save=save)
                save(checkpoint, {"identity": digest, "response": response})
                return response

            original = checked("primary", original_prompt)
            moderation = checked("moderation", f"{prompt}\n{MODERATOR}\nVerify each tick and the exact original figure "
                                 f"bounds independently. If the original bounds crop the answer or include unrelated "
                                 f"material, return corrected_figure_bounds and set figure_verified to false. "
                                 f"Otherwise leave corrected_figure_bounds null.\n{packed(original)}")
            revised = {
                qid: {"guideline": row["review"]["revision"] or original[qid]["guideline"],
                      "figure_bounds": (row["corrected_figure_bounds"] if row["corrected_figure_bounds"] is not None
                                        else original[qid]["figure_bounds"])}
                for qid, row in moderation.items() if row["review"]["revision"] or row["corrected_figure_bounds"] is not None
            }
            verified = None

            def verify(qid):
                nonlocal verified
                if verified is None:
                    verified = checked("verification", f"{prompt}\n{VERIFY}\nFor each revision check whether the exact "
                                       f"figure bounds enclose the complete answer figure and exclude unrelated material. "
                                       f"Assess the supplied revisions.\n{packed(revised)}")
                return verified[qid]

            for q in group:
                qid = str(q["question_id"])
                asset, packet = question_assets[qid], _admission_packet(qid, packets)
                draft, review = original[qid], moderation[qid]
                outcome = evaluate(draft["guideline"], lambda _: review["review"], lambda _: verify(qid)["review"], packet)
                if outcome["guideline"]:
                    bounds, figure_verified = _figure_decision(draft, review, lambda: verify(qid))
                    outcome["figure_bounds"] = bounds
                    if not figure_verified:
                        outcome["issues"].append("source_figure_unverified")
                if outcome["guideline"] and not outcome["issues"]:
                    try:
                        figures = _figure(asset, qid, bounds)
                        target = copy.deepcopy(q)
                        target["spatial_visual_groups"] = figures
                        candidate = project(target, packet, outcome["guideline"], outcome,
                                            owned_figures={key: figure for key, figure in enumerate(figures)})
                        if build_semantic_plan({"questions": [candidate]})[1]:
                            raise ValueError("Mark shorthand requires clarification before projection")
                    except ValueError:
                        outcome["issues"].append("source_projection_unverified")
                    else:
                        projected[qid] = candidate
                records[qid] = {**outcome, "source_sha256": packet["crop_sha256"], "admitted": qid in projected}
                if qid not in projected:
                    result["exceptions"].append(_exception(q, asset, outcome))
        for index, question in enumerate(result["questions"]):
            qid = str(question["question_id"])
            if qid in projected:
                result["questions"][index] = projected[qid]
            elif qid in records:
                # Incomplete working remains in the audit, outside scoring.
                question.update(mark_points=[], computed_shorthand_marks=0)
        save(SOURCE_ADMISSION_ARTIFACT, records)
        return result, records
