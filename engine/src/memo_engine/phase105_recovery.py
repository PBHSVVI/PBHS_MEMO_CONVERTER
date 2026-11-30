"""Plan and run the single private complete-question recovery on saved evidence."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

from jsonschema import Draft202012Validator

from .ai_router import ProviderError
from .guideline_editor import bind_editor_result, editor_schema, equivalent_reading, question_packet
from .guideline_verification import CHECKS, _with_repairs
from .openai_adapter import OpenAIInterpreter, complete_guideline_ceiling
from .openai_credit import BUCKET, reconcile_ledger
from .phase105_credit import EXTENSION, MAX_REQUESTS, REQUEST_CEILING_NUSD, RecoveryLedger, extension_usage, recovery_capacity


PHASE104_RUN = "46350455567"
SOURCE_QUESTIONS = frozenset({"3.1.2", "6.1"})


class QuestionRecovery:
    def __init__(self, db, trial, job, structure, visual, crops):
        self.db, self.trial, self.job, self.crops = db, trial, job, crops
        self.saved = db.download_json(BUCKET, f"{trial.owner_id}/phase104-comparisons/{PHASE104_RUN}/verification.json")
        self.assets = {asset["path"]: asset for asset in visual["assets"]}
        self.questions = [q for q in structure["questions"] if not q.get("context_only")]
        self.pending = {key for key, row in self.saved["items"].items()
                        if not row["accepted"] and row["question_id"] not in SOURCE_QUESTIONS}
        self.owned = {}
        for observation in visual["evidence"]:
            if (observation.get("effective") is True and observation.get("association_status") == "owned"
                    and observation["kind"] in {"answer", "answer_working", "diagram_entry"}
                    and observation.get("owned_question_ref")):
                self.owned.setdefault(str(observation["owned_question_ref"]), []).append(observation["transcription"])
        self.schema = editor_schema(CHECKS)
        self.tasks = {}
        self.results = {}
        self.provider_errors = {}

    def prepare(self, draft, record, ref, key):
        if key not in self.pending:
            return
        prior = self.saved["items"][key]
        if prior["source_crop_digest"] != self.assets[ref]["sha256"] or record["verification"] != prior["verification"]:
            raise ValueError("Saved question verification did not match this crop")
        # A saved repair is the proposal being independently checked. Newly
        # introduced mathematical readings require another independent check.
        candidate = record["draft"]
        previous = record["verification"]
        if previous["decision"] == "repairable" and not record.get("repaired"):
            candidate = _with_repairs(candidate, previous) or candidate
        qid = draft["question_id"]
        ordered = sorted(self.questions, key=lambda q: tuple(map(int, str(q["question_id"]).split("."))))
        position = next(i for i, q in enumerate(ordered) if q["question_id"] == qid)
        parent = qid.split(".")[0]
        preceding = [q for q in ordered[:position] if str(q["question_id"]).split(".")[0] == parent]
        immediate_parent = qid.rpartition(".")[0]
        related = [
            q for q in preceding if str(q["question_id"]).rpartition(".")[0] == immediate_parent
        ]
        neighbours = list({q["question_id"]: q for q in preceding[:1] + preceding[-2:] + related[-1:]}.values())
        filing = self.job.get("filing_metadata") or {}
        context = {
            "metadata": {field: filing[field] for field in ("subject_scope", "assessment_type", "form", "year", "term", "paper")
                         if field in filing},
            "parent_question": parent,
            "family_allocations": [{
                "question": q["question_id"], "marks": q["printed_marks"], "logical_page": q.get("source_logical_page"),
            } for q in ordered if str(q["question_id"]).split(".")[0] == parent],
            "available_related_source": [{
                "question": q["question_id"], "source_line": str(q.get("source_line") or "")[:700],
                "saved_readings": [text[:320] for text in self.owned.get(q["question_id"], [])[:5] if text],
            } for q in neighbours],
            "teacher_confirmed_corrections": [],  # the bound replay refuses any live corrections
        }
        prompt, labels, explicit = question_packet(candidate, context)
        crop = self.crops[ref]
        if hashlib.sha256(crop).hexdigest() != self.assets[ref]["sha256"]:
            raise ValueError("Recovery would use a different crop")
        ceiling = complete_guideline_ceiling(prompt, self.schema, crop)
        self.tasks[key] = (candidate, prompt, labels, explicit, ref, ceiling)

    def check_coverage(self, baseline):
        old = self.saved["items"]
        if (len(self.questions) != 36 or sum(q["printed_marks"] for q in self.questions) != 100
                or len({q["question_id"].split(".")[0] for q in self.questions}) != 7
                or set(old) != set(baseline["items"])
                or any(old[key]["accepted"] != row["accepted"] for key, row in baseline["items"].items())
                or set(self.tasks) != self.pending or len(self.tasks) != MAX_REQUESTS):
            raise ValueError("Recovery does not match the qualified 36-item baseline")

    def plan(self, baseline):
        self.check_coverage(baseline)
        base, _, worst = recovery_capacity(self.db)
        caps = [task[-1] for task in self.tasks.values()]
        return {
            "maximum_requests": MAX_REQUESTS, "plan_fits_request_limits": max(caps) <= REQUEST_CEILING_NUSD,
            "largest_request_ceiling_nusd": max(caps), "request_envelopes_total_nusd": sum(caps),
            "existing_trial_slots": base["available_trial_slots"], "base_priced_nusd": base["priced_nusd"],
            "worst_cumulative_nusd": worst, "trial_active": self.trial.not_before <= datetime.now(UTC) <= self.trial.expires_at,
            "source_decisions": sorted(SOURCE_QUESTIONS),
            "target_items": sorted(task[0]["question_id"] for task in self.tasks.values()),
        }

    def run(self, private_prefix, progress):
        self.trial.require_active(datetime.now(UTC))
        if max(task[-1] for task in self.tasks.values()) > REQUEST_CEILING_NUSD:
            raise ValueError("A planned request exceeds its approved ceiling")
        job_id = self.job["id"]
        ledger = RecoveryLedger(self.db, job_id, self.trial.source_sha256, os.environ["GITHUB_RUN_ID"])
        self.infer(self.tasks, private_prefix, progress, ledger)
        after = reconcile_ledger(self.db)
        extra = extension_usage(self.db)
        before = ledger.before
        return {
            "requests": after["trial_reservations"] - before["trial_reservations"] + extra["reservations"],
            "successful_responses": after["trial_provider_successes"] - before["trial_provider_successes"]
            + extra["provider_successes"],
            "input_tokens": after["trial_input_tokens"] - before["trial_input_tokens"] + extra["input_tokens"],
            "output_tokens": after["trial_output_tokens"] - before["trial_output_tokens"] + extra["output_tokens"],
            "new_priced_nusd": after["trial_priced_nusd"] - before["trial_priced_nusd"] + extra["priced_nusd"],
            "cumulative_priced_nusd": after["priced_nusd"] + extra["priced_nusd"],
            "uncertain_charges": after["uncertain_charges"] + extra["uncertain_charges"],
            "worst_cumulative_nusd": ledger.worst,
            "provider_errors": dict(Counter(self.provider_errors.values())),
        }

    def infer(self, tasks, private_prefix, progress, ledger):
        job_id = self.job["id"]
        env = {**os.environ, "MEMO_LUNA_BOUND_JOB": job_id, "MEMO_JOB_ID": job_id}
        interpreter = OpenAIInterpreter(ledger, env, job_id=job_id)
        blocked = Event()
        deadline = time.monotonic() + 26 * 60

        def assess(entry):
            key, task = entry
            candidate, prompt, _, _, ref, _ = task
            if blocked.is_set():
                return key, None, "not_attempted_after_provider_failure"
            self.trial.require_active(datetime.now(UTC))
            progress("editor_attempt", {"question": candidate["question_id"]})
            try:
                response = interpreter.complete_guideline(
                    prompt, self.schema, self.crops[ref], self.assets[ref]["mime_type"], deadline=deadline,
                )
            except ProviderError as error:
                if error.category not in {"content_request", "permanent_schema"}:
                    blocked.set()
                return key, None, error.code
            self.db.upload_json(BUCKET, f"{private_prefix}/editor/{key}.json", {
                "draft_digest": key, "source_crop_digest": self.assets[ref]["sha256"], "candidate": candidate,
                "response": response.value, "model": response.model, "usage": response.usage,
            }, upsert=False)
            return key, response.value, None

        with ThreadPoolExecutor(max_workers=3) as workers:
            for key, outcome, failure in workers.map(assess, tasks.items()):
                if failure:
                    self.provider_errors[key] = failure
                else:
                    self.results[key] = outcome
                    self.tasks[key] = tasks[key]

    def apply(self, draft, record, ref, key):
        if key not in self.results:
            return None
        candidate, _, labels, explicit, expected_ref, _ = self.tasks[key]
        if ref != expected_ref:
            raise ValueError("Recovery scope changed between verification and admission")
        outcome = self.results[key]
        points, reasons = bind_editor_result(candidate, outcome, labels, explicit, CHECKS)
        return candidate, outcome, points, reasons

    def reuse(self, baseline, recovery_run):
        self.check_coverage(baseline)
        if not re.fullmatch(r"\d{1,20}", recovery_run):
            raise ValueError("An exact private response run is required")
        claim = self.db.download_json(BUCKET, f"{EXTENSION}/claim.json")
        if (claim["run_id"] != recovery_run or claim["job_id"] != self.job["id"]
                or claim["source_sha256"] != self.trial.source_sha256):
            raise ValueError("The recovery response run does not match the original claim")
        prefix = f"{self.trial.owner_id}/phase105-comparisons/{recovery_run}"
        cached = self.db.download_json(BUCKET, f"{prefix}/verification.json")
        if set(cached["items"]) != set(baseline["items"]):
            raise ValueError("The saved recovery generation is incomplete")
        validator = Draft202012Validator(self.schema)
        for key, (candidate, _, _, _, ref, _) in self.tasks.items():
            saved = self.db.download_json(BUCKET, f"{prefix}/editor/{key}.json")
            if (saved["draft_digest"] != key or saved["candidate"] != candidate
                    or saved["source_crop_digest"] != self.assets[ref]["sha256"]
                    or not validator.is_valid(saved["response"])
                    or saved["response"] != cached["items"][key]["editor"]["outcome"]):
                raise ValueError("A saved complete response differs from its original source and draft")
            self.results[key] = saved["response"]
        return cached

    def outcomes(self, verification):
        return [
            {
                "question": row["question_id"], "accepted": row["accepted"],
                "printed_marks": row["draft"]["printed_total"],
                "decision": (row.get("editor") or {}).get("outcome", {}).get("decision"),
                "reasons": (row.get("editor") or row["admission"])["rejection_reasons"],
                "provider_error": self.provider_errors.get(key),
                "material_reading_differences": sum(
                    reading["observation"] not in self.tasks[key][2]
                    or not equivalent_reading(self.tasks[key][2][reading["observation"]], reading)
                    for reading in self.results.get(key, {}).get("readings", [])
                ),
            }
            for key, row in verification["items"].items()
        ]
