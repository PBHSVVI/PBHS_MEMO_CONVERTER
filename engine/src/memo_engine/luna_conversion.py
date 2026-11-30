"""Source-local Luna authoring for the ordinary worker, with independent moderation."""

from __future__ import annotations

import copy
import hashlib
import re
import time
from datetime import UTC, datetime
from itertools import groupby

from .ai_router import ProviderError
from .luna_trial import LunaTrialFailure
from .openai_adapter import OpenAIInterpreter
from .openai_credit import BUCKET, PBHS_URL
from .primary_guideline import _arr, _obj, fingerprint, packed, source_packet
from .rolling_credit import Phase107CreditRPC, RollingRequestLedger
from .semantic import build_semantic_plan
from .simple_guideline import AUTHOR, CHECKS, MODERATOR, VERIFY, compile_guideline, evaluate, guideline_schema, project, review_schema
from .visual_evidence import spatial_visual_groups


SOURCE_CONVERSION_VERSION = "source-memo-guidelines-v1"
SOURCE_ADMISSION_ARTIFACT = "admission-v3"
CONVERTER_ISSUE = "source_guideline_unverified"
TEACHER_DECISION = "source_marking_clarification"
MAX_GROUP_ITEMS = 12
RECOVERY_GROUP = 6
RECOVERABLE_RESPONSE_ERRORS = {"OPENAI_INCOMPLETE", "OPENAI_SCHEMA_INVALID"}
PRINTED_ANSWER_FIGURE = re.compile(
    r"\bon (?:the |a )?number\s*line\b|\b(?:sketch|draw|plot)\b.{0,65}\b(?:graph|diagram|axes|curve|line)\b", re.I,
)
PRINTED_SHARED_FIGURE = re.compile(r"\b(?:sketched|plotted) below\b|\b(?:graph|diagram|figure)s? (?:shown )?below\b", re.I)
COMMON = """Convert the teacher's existing mathematics, method, working, marking ticks,
conditional awards and alternatives. Treat the images as the original evidence and OCR as a locator.
Read the actual coloured annotations before naming an award. Keep an unlabelled tick on a factoring,
inversion, substitution or other operation as a method award when it rewards doing that operation.
Do not infer CA solely because a result depends on preceding working. CA requires visible source
notation or an explicit instruction permitting follow-through. Record the literal evidence in source_note.
Continue lines that start with an equals sign in the same method. Start a separate route only if the
source actually offers a separate complete method, never for the next stage of the same calculation.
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


def _figure_expected(question):
    pattern = PRINTED_SHARED_FIGURE if question.get("context_only") else PRINTED_ANSWER_FIGURE
    return bool(pattern.search(str(question.get("source_line") or "")))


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


def _schemas(ids, parents=()):
    figure = {"anyOf": [{"type": "null"}, {**_arr({"type": "integer", "minimum": 0, "maximum": 1000}, 4), "minItems": 4}]}
    checked_figure = {"type": "boolean"}
    return {
        "primary": _obj(**{qid: _obj(guideline=guideline_schema(), figure_bounds=figure) for qid in ids},
                        **{qid: _obj(figure_bounds=figure) for qid in parents}),
        "moderation": _obj(**{qid: _obj(review=review_schema(), figure_verified=checked_figure,
                                        corrected_figure_bounds=figure) for qid in ids},
                           **{qid: _obj(figure_verified=checked_figure, corrected_figure_bounds=figure) for qid in parents}),
        "verification": _obj(**{qid: _obj(review=review_schema(correction=False), figure_verified=checked_figure)
                                  for qid in ids}, **{qid: _obj(figure_verified=checked_figure) for qid in parents}),
    }


def _figure_decision(draft, review, verify):
    corrected = review["corrected_figure_bounds"]
    if corrected is None:
        return draft["figure_bounds"], review["figure_verified"]
    # The second independent check sees and approves these exact revised bounds.
    verdict = verify()
    return corrected, verdict.get("review", {}).get("decision", "approved") == "approved" and verdict["figure_verified"]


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


def _expanded_source(source, asset, questions):
    """Consult adjacent page pixels while protecting neighbouring labels and ownership."""
    import pymupdf

    x0, y0, x1, y1 = asset["render_bbox"]
    _, page_top, _, page_bottom = asset["page_bbox"]
    render = [x0, max(page_top, y0 - 36), x1, min(page_bottom, y1 + 36)]
    image_bounds = [max(asset["page_bbox"][0], x0), max(render[1], y0 - 12), x1, min(render[3], y1 + 12)]
    for question in questions:
        box = question.get("source_label_bbox")
        if question.get("source_page") != asset["page"] or not box or question["question_id"] in asset["question_refs"]:
            continue
        if box[3] <= y0:
            image_bounds[1] = max(image_bounds[1], box[3])
        elif box[1] >= y1:
            image_bounds[3] = min(image_bounds[3], box[1])
    with pymupdf.open(stream=source, filetype="pdf") as doc:
        pixmap = doc[asset["page"] - 1].get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=pymupdf.Rect(render), alpha=False)
        data = pixmap.tobytes("png")
    digest = hashlib.sha256(data).hexdigest()
    return {**asset, "path": f"internal/visual/regions/expanded-{digest[:24]}.png", "sha256": digest,
            "size_bytes": len(data), "pixel_width": pixmap.width, "pixel_height": pixmap.height,
            "render_bbox": render, "owned_bbox": image_bounds}, data


def _project_guideline(question, packet, asset, outcome, bounds):
    figures = _figure(asset, packet["question"], bounds)
    target = {**question, "spatial_visual_groups": figures}
    projected = project(target, packet, outcome["guideline"], outcome, owned_figures=dict(enumerate(figures)))
    if build_semantic_plan({"questions": [projected]})[1]:
        raise ValueError("Mark shorthand requires clarification before projection")
    return projected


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

    def _cached_request(self, key, stage, prompt, schema, images, load, save):
        checkpoint = f"{key}-{stage}"
        identity = fingerprint([key, stage, prompt, schema, [hashlib.sha256(image).hexdigest() for image, _ in images]])
        saved = load(checkpoint)
        if saved:
            if saved["identity"] != identity:
                raise ValueError("Saved source interpretation does not match this request")
            if saved.get("response_error") in RECOVERABLE_RESPONSE_ERRORS:
                raise ProviderError(saved["response_error"], "The saved source response was incomplete.")
            return saved["response"]
        try:
            response = self._ask(key=key, stage=stage, prompt=prompt, schema=schema, images=images, save=save)
        except ProviderError as error:
            if error.code in RECOVERABLE_RESPONSE_ERRORS:
                save(checkpoint, {"identity": identity, "response_error": error.code})
            raise
        save(checkpoint, {"identity": identity, "response": response})
        return response

    def _recover(self, requests, structure, source, load_crop, store_crop, load, save):
        """One focused corrective draft and one independent check, with no recursive retries."""
        selected = list(requests)[:MAX_GROUP_ITEMS]
        if not selected:
            return {}
        leaves = [qid for qid in selected if requests[qid]["packet"] is not None]
        parents = [qid for qid in selected if qid not in leaves]
        schemas = _schemas(leaves, parents)
        packets, images = {}, []
        for qid in selected:
            row = requests[qid]
            asset = row["asset"]
            if row["figure"]:
                asset, image = _expanded_source(source, asset, structure["questions"])
                store_crop(asset["path"], image)
            else:
                image = load_crop(asset["path"])
            row["recovery_asset"] = asset
            packets[qid] = {"image_number": len(images) + 1, "packet": row["packet"],
                            "unresolved": row["outcome"], "context_only": qid in parents,
                            "owned_bounds": asset["owned_bbox"], "image_bounds": asset["render_bbox"]}
            images.append((image, asset["mime_type"]))
        recovery_key = source_group_key(self.job_id, self.trial.source_sha256, RECOVERY_GROUP)
        context = f"{COMMON}\nOriginal question crops; some include extra page context.\n{packed(packets)}"
        solution = self._cached_request(recovery_key, "primary", f"{context}\n{AUTHOR}\n"
            "Resolve only the listed conversion defects. Return complete original working and a source-faithful scheme. "
            "Use the actual source to settle ambiguous characters when the calculation confirms the reading. "
            "A clearly incorrect source value must be raised for teacher confirmation. Unscored shared parents have only "
            "a figure field. Preserve their printed graphs, independent of marks. Return null only if there is no relevant figure.",
            schemas["primary"], images, load, save)
        checked = self._cached_request(recovery_key, "moderation", f"{context}\n{VERIFY}\n"
            "Check revised figure bounds against the whole supplied image, including labels and arrowheads. "
            "For unscored parents, assess only the shared figure.\n" + packed(solution),
            schemas["verification"], images, load, save)
        results = {}
        for qid, proposal in solution.items():
            row, verdict = requests[qid], checked[qid]
            bounds = proposal["figure_bounds"]
            if not verdict["figure_verified"] or (row["figure"] and bounds is None):
                continue
            asset = row["recovery_asset"]
            if qid in parents:
                try:
                    results[qid] = ({**row["question"], "spatial_visual_groups": _figure(asset, qid, bounds)}, None)
                except ValueError:
                    continue
                continue
            draft, review = proposal["guideline"], verdict["review"]
            if draft["decision"] == review["decision"] == "teacher_decision":
                results[qid] = (None, {"primary": draft, "moderation": review, "verification": None,
                                      "guideline": None, "issues": ["teacher_decision"]})
                continue
            if review["decision"] != "approved" or not all(review[name] for name in CHECKS):
                continue
            packet = {**row["packet"], "crop_sha256": asset["sha256"]}
            guideline, issues = compile_guideline(draft, packet)
            if not issues:
                outcome = {"primary": draft, "moderation": review, "verification": None,
                           "guideline": guideline, "issues": [], "figure_bounds": bounds}
                try:
                    results[qid] = (_project_guideline(row["question"], packet, asset, outcome, bounds), outcome)
                except ValueError:
                    continue
        return results

    def convert(self, structure, normalized, visual, *, load_crop, load, save, source, store_crop):
        scored = [q for q in structure["questions"] if not q.get("context_only") and q.get("printed_marks")]
        groups = _group_questions(scored)
        if not 1 <= len(groups) < 5:
            raise LunaTrialFailure("LUNA_SOURCE_SCOPE_UNSUPPORTED", "The source needs a different approved conversion scope.")
        result = copy.deepcopy(structure)
        projected, records, recovery = {}, {}, {}
        parent_questions = {str(q["question_id"]): q for q in structure["questions"] if q.get("context_only")}
        seen_parents = set()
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
            contexts, parent_assets = [], {}
            for asset in visual["assets"]:
                if not any(any(qid.startswith(str(parent)+".") for qid in packets)
                           for parent in asset.get("question_refs", [])):
                    continue
                refs = [str(parent) for parent in asset["question_refs"] if str(parent) in parent_questions]
                if len(refs) != 1 or len(images) >= 20:
                    continue
                image = load_crop(asset["path"])
                if hashlib.sha256(image).hexdigest() != asset["sha256"]:
                    raise ValueError("The source context image differs from its bound crop")
                images.append((image, asset["mime_type"]))
                contexts.append({"image_number": len(images), "context_for": refs})
                if refs[0] not in seen_parents:
                    parent_assets[refs[0]] = asset
                    seen_parents.add(refs[0])
            images = tuple(images)
            schemas = _schemas(packets, parent_assets)
            prompt = (f"{COMMON}\nQuestion crops in image order\n{packed(packets)}\nShared context images\n{packed(contexts)}"
                      f"\nUnscored parents needing figure inspection: {packed(list(parent_assets))}. "
                      "For each of these assess the shared printed diagram only. Use null when there is no figure. "
                      "Keep the complete shared figure once, without including the question wording.")
            original_prompt = f"{prompt}\n{AUTHOR}\nExamples of presentation only\n{packed(self.examples)}"
            def checked(stage, instructions):
                return self._cached_request(key, stage, instructions, schemas[stage], images, load, save)

            original = checked("primary", original_prompt)
            try:
                moderation = checked("moderation", f"{prompt}\n{MODERATOR}\nFor unchanged items use a short explanation and "
                                     f"a null revision. Verify each tick and the exact original figure bounds independently. "
                                     f"If the original bounds crop the answer or include unrelated material, return "
                                     f"corrected_figure_bounds and set figure_verified to false. Otherwise leave "
                                     f"corrected_figure_bounds null.\n{packed(original)}")
            except ProviderError as error:
                if error.code not in RECOVERABLE_RESPONSE_ERRORS:
                    raise
                for q in group:
                    qid = str(q["question_id"])
                    draft = original[qid]
                    outcome = {"primary": draft["guideline"], "moderation": {"decision": "insufficient", "explanation": ""},
                               "verification": None, "guideline": None, "issues": ["source_group_moderation_incomplete"]}
                    packet, asset = _admission_packet(qid, packets), question_assets[qid]
                    records[qid] = {**outcome, "source_sha256": packet["crop_sha256"], "admitted": False}
                    recovery[qid] = {"question": q, "asset": asset, "packet": packet, "outcome": outcome,
                                     "figure": draft["figure_bounds"] is not None or _figure_expected(q)}
                for qid, asset in parent_assets.items():
                    recovery[qid] = {"question": parent_questions[qid], "asset": asset, "packet": None,
                                     "outcome": {"issues": ["source_context_figure_unverified"]},
                                     "figure": original[qid]["figure_bounds"] is not None or _figure_expected(parent_questions[qid])}
                continue
            revised = {
                qid: {"guideline": row.get("review", {}).get("revision") or original[qid].get("guideline"),
                      "figure_bounds": (row["corrected_figure_bounds"] if row["corrected_figure_bounds"] is not None
                                        else original[qid]["figure_bounds"])}
                for qid, row in moderation.items() if row.get("review", {}).get("revision") or row["corrected_figure_bounds"] is not None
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
                    if not figure_verified or (bounds is None and _figure_expected(q)):
                        outcome["issues"].append("source_figure_unverified")
                if outcome["guideline"] and not outcome["issues"]:
                    try:
                        candidate = _project_guideline(q, packet, asset, outcome, bounds)
                    except ValueError:
                        outcome["issues"].append("source_projection_unverified")
                    else:
                        projected[qid] = candidate
                records[qid] = {**outcome, "source_sha256": packet["crop_sha256"], "admitted": qid in projected}
                if qid not in projected and _exception(q, asset, outcome)["category"] != TEACHER_DECISION:
                    recovery[qid] = {"question": q, "asset": asset, "packet": packet, "outcome": outcome,
                                     "figure": (_figure_expected(q) or draft["figure_bounds"] is not None
                                                or review["corrected_figure_bounds"] is not None)}
            for qid, asset in parent_assets.items():
                bounds, verified_figure = _figure_decision(original[qid], moderation[qid], lambda: verify(qid))
                if verified_figure and (bounds is not None or not _figure_expected(parent_questions[qid])):
                    try:
                        projected[qid] = {**parent_questions[qid], "spatial_visual_groups": _figure(asset, qid, bounds)}
                        continue
                    except ValueError:
                        pass
                recovery[qid] = {"question": parent_questions[qid], "asset": asset, "packet": None,
                                 "outcome": {"issues": ["source_context_figure_unverified"]},
                                 "figure": bounds is not None or _figure_expected(parent_questions[qid])}
        try:
            recovered = self._recover(recovery, structure, source, load_crop, store_crop, load, save)
        except ProviderError as error:
            if error.code not in RECOVERABLE_RESPONSE_ERRORS:
                raise
            recovered = {}
        for qid, (candidate, outcome) in recovered.items():
            if candidate is not None:
                projected[qid] = candidate
            if outcome is not None:
                records[qid] = {**records[qid], **outcome, "bounded_recovery": True, "admitted": candidate is not None}
        source_assets = {str(asset["question_refs"][0]): asset for asset in visual["assets"]
                         if len(asset.get("question_refs") or []) == 1}
        for q in structure["questions"]:
            qid = str(q["question_id"])
            if qid in records and qid not in projected:
                result["exceptions"].append(_exception(q, source_assets[qid], records[qid]))
            elif qid in recovery and qid not in projected:
                result["exceptions"].append({"category": CONVERTER_ISSUE, "level": "red", "affected_id": qid,
                                             "message": "The shared source figure still needs a conversion check."})
        for index, question in enumerate(result["questions"]):
            qid = str(question["question_id"])
            if qid in projected:
                result["questions"][index] = projected[qid]
            elif qid in records:
                # Incomplete working remains in the audit, outside scoring.
                question.update(mark_points=[], computed_shorthand_marks=0)
        save(SOURCE_ADMISSION_ARTIFACT, records)
        return result, records
