from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from engine.src.memo_engine import cli, luna_trial, openai_adapter
from engine.src.memo_engine.ai_router import ProviderError
from engine.src.memo_engine.luna_trial import (
    AUTHORIZATION_ENV, BINDING_PATH, LunaTrial, LunaTrialFailure, archive_previous_visual_attempt,
)
from engine.src.memo_engine.openai_credit import (
    LEDGER, PBHS_URL, PILOT_JOB, CreditLedger, reconcile_ledger, require_trial_capacity,
)

OWNER = "11111111-2222-4333-8444-555555555555"
JOB = "22222222-3333-4444-8555-666666666666"
DATA = b"%PDF-synthetic test"
DIGEST = hashlib.sha256(DATA).hexdigest()
NOW = datetime.now(UTC)


def authorization(**overrides):
    return json.dumps({
        "owner_id": OWNER, "source_name": "synthetic trial.pdf", "source_sha256": DIGEST,
        "not_before": (NOW - timedelta(hours=1)).isoformat(),
        "expires_at": (NOW + timedelta(hours=23)).isoformat(), **overrides,
    })


def job(**overrides):
    return {
        "id": JOB, "user_id": OWNER, "source_filename": "synthetic trial.pdf",
        "source_path": f"{OWNER}/{JOB}/source/synthetic.pdf", "source_mime": "application/pdf",
        "created_at": NOW.isoformat(), "status": "dispatched", "stage": "dispatch",
        "filing_contract_version": "1.0",
        "filing_metadata": {"subject_scope": "mathematics", "assessment_type": "examination", "form": 3,
                            "year": 2026, "term": 4, "paper": {"applicability": "required", "value": 1}},
        **overrides,
    }


class PrivateStorage:
    base = PBHS_URL

    def __init__(self, legacy_slots=92):
        self.files = {}
        self.lock = threading.Lock()
        for slot in range(legacy_slots):
            self.files[f"{LEDGER}/{slot:03d}-reservation.json"] = {
                "stage": "visual", "request_ceiling_nusd": 20_000_000,
            }
            self.files[f"{LEDGER}/{slot:03d}-receipt.json"] = {
                "charged_budget_nusd": 500_000, "usage": {"estimated_cost_nusd": 500_000},
            }

    def upload_json(self, _bucket, path, value, *, upsert=True):
        with self.lock:
            if not upsert and path in self.files:
                raise ValueError("Already exists") from urllib.error.HTTPError(
                    "https://example.invalid", 409, "conflict", {}, None,
                )
            self.files[path] = value

    def download_json(self, _bucket, path):
        return self.files[path]

    def _request_json(self, method, path, *, body):
        assert method == "POST" and path == "/storage/v1/object/list/memo-files"
        return [{"name": path.rsplit("/", 1)[1]} for path in sorted(self.files)
                if path.rsplit("/", 1)[0] == body["prefix"]]


def test_owner_upload_routes_before_the_credential_is_injected(monkeypatch, tmp_path):
    output = tmp_path / "gh-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("MEMO_JOB_ID", JOB)
    monkeypatch.setenv(AUTHORIZATION_ENV, authorization())
    monkeypatch.setattr(luna_trial, "SupabaseRest", lambda: SimpleNamespace(base=PBHS_URL, get_job=lambda _: job()))
    assert luna_trial.main() == 0
    assert output.read_text().strip() == "luna_trial=true"
    assert not luna_trial.select_trial(job(id=PILOT_JOB), authorization())
    assert not luna_trial.select_trial(job(user_id="someone-else"), authorization())
    assert not luna_trial.select_trial(job(created_at=(NOW - timedelta(days=1)).isoformat()), authorization())
    assert not luna_trial.select_trial(job(source_filename="other.pdf", filing_metadata={}), authorization())
    # Wrong filing for the intended file still reaches the fail-closed gate.
    assert luna_trial.select_trial(job(filing_metadata={}), authorization())


def test_wrong_digest_or_expired_authorization_never_claims():
    store = PrivateStorage()
    trial = LunaTrial.parse(authorization())
    with pytest.raises(LunaTrialFailure, match="do not match"):
        trial.bind(store, job(), "0" * 64, now=NOW)
    with pytest.raises(LunaTrialFailure, match="window is closed"):
        trial.bind(store, job(), DIGEST, now=NOW + timedelta(days=2))
    assert BINDING_PATH not in store.files


def test_only_one_matching_upload_can_claim_the_trial():
    store = PrivateStorage()
    trial = LunaTrial.parse(authorization())
    ids = [JOB, "22222222-3333-4444-8555-666666666667"]

    def bind(identifier):
        try:
            trial.bind(store, job(id=identifier), DIGEST, now=NOW)
            return identifier
        except LunaTrialFailure as error:
            assert error.code == "LUNA_TRIAL_ALREADY_BOUND"
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(bind, ids))
    winner, = (identifier for identifier in results if identifier is not None)
    assert store.files[BINDING_PATH]["job_id"] == winner
    assert bind(winner) == winner  # The same durable job can resume.


def test_trial_budget_preserves_legacy_capacity_and_charges_unknown_requests_conservatively():
    store = PrivateStorage()
    assert require_trial_capacity(store, unstarted=True)["supervised_worst_case_nusd"] == 1_706_000_000
    legacy = CreditLedger(store)
    fresh = CreditLedger(store, bound_trial_job_id=JOB)
    assert legacy.reserve("semantic", 20_000_000).slot == 92
    assert fresh.reserve("visual", 15_000_000).slot == 100
    report = reconcile_ledger(store)
    assert report["available_worker_slots"] == 7 and report["available_trial_slots"] == 99
    assert report["accounted_upper_nusd"] == 81_000_000 and report["uncertain_charges"] == 2
    assert report["supervised_worst_case_nusd"] == 1_706_000_000
    with pytest.raises(ProviderError, match="exceeds"):
        fresh.reserve("visual", 15_000_001)
    with pytest.raises(ProviderError, match="ceiling"):
        require_trial_capacity(PrivateStorage(legacy_slots=0))
    with pytest.raises(ProviderError, match="ceiling"):
        require_trial_capacity(store, unstarted=True)


def test_worker_uses_only_luna_and_separates_provider_failure_from_teacher_review(monkeypatch):
    for key, value in {
        AUTHORIZATION_ENV: authorization(), "MEMO_LUNA_TRIAL_SELECTED": "true",
        "MEMO_OPENAI_INCLUDED_CREDIT_CONFIRMED": "true", "MEMO_OPENAI_SCHOOL_PRIVATE_APPROVED": "true",
        "MEMO_OPENAI_ENABLED": "true", "MEMO_OPENAI_ORGANIZATION": "org_test", "MEMO_OPENAI_PROJECT": "proj_test",
        "OPENAI_API_KEY": "synthetic-only", "SUPABASE_URL": PBHS_URL,
        "MEMO_APPROVED_PROVIDERS": "groq,cloudflare,mistral",
    }.items():
        monkeypatch.setenv(key, value)
    calls = []

    class WorkerDB(PrivateStorage):
        current = job()
        events = []

        def get_job(self, _id):
            return dict(self.current)

        def patch_job(self, _id, expected, updates):
            assert self.current["status"] == expected
            self.current.update(updates)
            return dict(self.current)

        def add_event(self, _job, kind, _stage, payload=None):
            self.events.append((kind, payload))

        def download_object(self, _bucket, path):
            assert path == self.current["source_path"]
            return DATA

        def get_confirmed_corrections(self, _id):
            return []

    class Interpreter:
        def __init__(self, ledger, env, *, job_id):
            assert ledger.bound_trial_job_id == env["MEMO_LUNA_BOUND_JOB"] == job_id == JOB

        def visual(self):
            calls.append("visual")

        def marking(self):
            calls.append("marking")

        def verify_guideline(self):
            calls.append("verify")

        def semantic(self):
            raise ProviderError("OPENAI_RATE_LIMITED", "Luna temporarily rate limited the trial.")

    def visual(_source, _normalized, *, provider_fabric, **kwargs):
        assert set(provider_fabric.registry) == set(provider_fabric.adapters) == {"openai"}
        assert provider_fabric.registry["openai"].model_id == "gpt-6-luna"
        request = SimpleNamespace(task_type="visual_interpretation", privacy_classification="school_private")
        assert [provider.provider_id for provider in provider_fabric.eligible(request)] == ["openai"]
        assert "required_checkpoint_regions" not in kwargs
        provider_fabric.adapters["openai"]()
        return {"evidence": [{}]}, []

    def marking(structure, *_args, interpreter, **_kwargs):
        interpreter()
        return structure, {"summary": {}}

    def verify(*_args, verifier, **_kwargs):
        verifier()
        return {"summary": {}}

    def semantic(*_args, classifier, **_kwargs):
        classifier()

    db = WorkerDB()
    monkeypatch.setattr(cli, "OpenAIInterpreter", Interpreter)
    monkeypatch.setattr(cli, "ingest_bytes", lambda *_: {"source": {"sha256": DIGEST, "size_bytes": len(DATA)}})
    monkeypatch.setattr(cli, "normalize_source", lambda *_: {})
    monkeypatch.setattr(cli, "extract_visual_evidence", visual)
    monkeypatch.setattr(cli, "extract_structure", lambda *_: {"exceptions": []})
    monkeypatch.setattr(cli, "enrich_structure_phase7_5", lambda value, _: value)
    monkeypatch.setattr(cli, "fuse_visual_evidence", lambda value, _: value)
    monkeypatch.setattr(cli, "interpret_marking", marking)
    monkeypatch.setattr(cli, "verify_guideline", verify)
    monkeypatch.setattr(cli, "interpret_semantics", semantic)
    with pytest.raises(LunaTrialFailure) as failure:
        cli.run_job(JOB, db=db)
    assert failure.value.code == "OPENAI_RATE_LIMITED"
    assert calls == ["visual", "marking", "verify"]
    assert db.current["status"] == "failed_retryable" and db.current["stage"] == "luna_provider_failed"
    assert any(kind == "worker_failed" and payload["diagnostics"]["trial_stage"] == "semantic"
               for kind, payload in db.events)


def test_real_trial_interpreter_blocks_the_legacy_semantic_fallback(monkeypatch):
    worker = openai_adapter.OpenAIInterpreter(
        CreditLedger(PrivateStorage(), bound_trial_job_id=JOB),
        {"MEMO_LUNA_BOUND_JOB": JOB, "OPENAI_API_KEY": "synthetic-only",
         "MEMO_OPENAI_ORGANIZATION": "org_test", "MEMO_OPENAI_PROJECT": "proj_test",
         "MEMO_OPENAI_INCLUDED_CREDIT_CONFIRMED": "true",
         "MEMO_OPENAI_SCHOOL_PRIVATE_APPROVED": "true", "SUPABASE_URL": PBHS_URL,
         "GROQ_PLAN_MODE": "free_only", "GROQ_ZERO_COST_CONFIRMED": "true"},
        job_id=JOB,
    )

    def provider_failure(**_kwargs):
        raise ProviderError("OPENAI_RATE_LIMITED", "Synthetic provider failure.")

    def forbidden(*_args, **_kwargs):
        pytest.fail("Groq cannot be called for the bound trial")

    monkeypatch.setattr(worker, "_respond", provider_failure)
    monkeypatch.setattr(openai_adapter, "classify", forbidden)
    with pytest.raises(ProviderError) as failure:
        worker.semantic([{"candidate_id": "example"}])
    assert failure.value.code == "OPENAI_RATE_LIMITED"


def test_retry_archives_exact_bytes_before_the_previous_visual_attempt_is_replaced():
    store = PrivateStorage()
    store.download_object = store.download_json
    store.upload_object = lambda bucket, path, data, **kwargs: store.upload_json(
        bucket, path, data, upsert=kwargs["upsert"],
    )
    prefix = f"{OWNER}/{JOB}/internal"
    originals = {name: name.encode() for name in (
        "ingestion.json", "normalized.json", "visual/evidence.json", "visual/evidence.checkpoint.json",
    )}
    store.files.update({f"{prefix}/{name}": data for name, data in originals.items()})
    archive_previous_visual_attempt(store, job(attempt_count=2))
    archive_previous_visual_attempt(store, job(attempt_count=2))
    for name, data in originals.items():
        assert store.files[f"{prefix}/{name}"] == store.files[f"{prefix}/revisions/luna-before-attempt-2/{name}"] == data
