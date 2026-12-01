import json

import pytest

from engine.src.memo_engine.luna_trial import STAFF_TOKEN_ENV, main
from engine.src.memo_engine.openai_credit import PBHS_URL
from engine.src.memo_engine.rolling_credit import StaffCreditRPC


class StaffAPI:
    base = PBHS_URL

    def __init__(self, scope=True):
        self.calls = []
        self.reply = scope
        self.patches = []

    def _request_bytes(self, method, path, *, body, content_type, extra_headers):
        self.calls.append((method, path, json.loads(body)))
        assert extra_headers == {"X-PBHS-Staff-Luna-Worker": "d" * 64}
        assert content_type == "application/json"
        if isinstance(self.reply, Exception):
            raise self.reply
        return json.dumps(self.reply).encode()

    def patch_job(self, *args):
        self.patches.append(args)


def test_scope_and_settlement_use_the_same_job_bound_https_api():
    db = StaffAPI()
    credit = StaffCreditRPC(db, "d" * 64, "staff-job")
    assert credit.scope() and credit.scope("a" * 64)
    assert credit.settle({"item_key": "request"})
    assert db.calls == [
        ("POST", "/rest/v1/rpc/pbhs_staff_luna_scope", {"bound_job": "staff-job", "bound_digest": None}),
        ("POST", "/rest/v1/rpc/pbhs_staff_luna_scope", {"bound_job": "staff-job", "bound_digest": "a" * 64}),
        ("POST", "/rest/v1/rpc/pbhs_staff_luna_settle", {"bound_job": "staff-job", "item_key": "request"}),
    ]
    db.reply = "true"
    with pytest.raises(ValueError):
        credit.scope()


@pytest.mark.parametrize("decision", [True, False, RuntimeError("scope offline")])
def test_dispatch_resolves_staff_scope_before_injecting_provider_credentials(monkeypatch, tmp_path, decision):
    db = StaffAPI(decision)
    target = tmp_path / "actions-output"
    monkeypatch.setattr("engine.src.memo_engine.luna_trial.SupabaseRest", lambda: db)
    monkeypatch.setenv("MEMO_OPERATION", "process")
    monkeypatch.setenv("MEMO_LUNA_STAFF_CONFIGURED", "true")
    monkeypatch.setenv(STAFF_TOKEN_ENV, "d" * 64)
    monkeypatch.setenv("MEMO_JOB_ID", "staff-job")
    monkeypatch.setenv("GITHUB_OUTPUT", str(target))
    monkeypatch.delenv("MEMO_LUNA_TRIAL_AUTHORIZATION", raising=False)
    result = main()
    if isinstance(decision, Exception):
        assert result == 1 and not target.exists()
        assert db.patches[0][0:2] == ("staff-job", "dispatched")
        assert db.patches[0][2]["status"] == "failed_retryable"
    else:
        assert result == 0 and not db.patches
        assert target.read_text().splitlines() == ["luna_trial=false", f"luna_staff={str(decision).lower()}"]
