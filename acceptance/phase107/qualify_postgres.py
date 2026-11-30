"""Execute the proposed SQL against a disposable, network-isolated PostgreSQL 17."""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


IMAGE = "public.ecr.aws/supabase/postgres:17.11.0.006"
SQL = Path(__file__).with_name("rolling-credit.proposed.sql")
HTTPS_SQL = Path(__file__).with_name("rolling-credit-https.sql")
VERIFICATION_SQL = Path(__file__).parent.parent / "phase108" / "verification-slot.sql"
PHASE1013_SQL = Path(__file__).with_name("phase1013-limits.sql")
TOKEN = "d" * 64
JOB = "34567890-0000-4000-8000-012345678901"
SOURCE = "a" * 64
ITEMS = [f"{index:064x}" for index in range(1, 6)]


def command(*args, input_text=None):
    return subprocess.run(["docker", *args], input=input_text, text=True, capture_output=True, timeout=45)


def qualified(container):
    def sql(statement, *, worker=True, failure=None, role="service_role", token=TOKEN):
        if worker:
            headers = json.dumps({"x-pbhs-phase107-worker": token} if token else {})
            statement = f"SET ROLE {role}; SET request.headers = '{headers}';\n" + statement
        result = command("exec", "-i", container, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
                         "-U", "supabase_admin", "-d", "postgres", input_text=statement)
        if failure:
            assert result.returncode != 0 and failure in result.stderr, result.stderr
            return None
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def seed(settled=155_720_000, historical_headroom=200_000_000):
        keys = ",".join(f"'{item}'" for item in ITEMS)
        limits = json.dumps({item: dict.fromkeys(("primary", "moderation", "verification"), 250_000_000)
                             for item in ITEMS})
        sql(f"""TRUNCATE memo_credit.receipt, memo_credit.reservation, memo_credit.account;
            INSERT INTO memo_credit.account(phase, job_id, source_digest, history_digest, history_priced, history_settled,
                history_outstanding, history_uncertain, legacy_headroom, allowed_items, request_limits, not_before, expires_at)
            VALUES ('phase107','{JOB}','{SOURCE}',repeat('b',64),{settled},{settled},0,0,{historical_headroom},
                ARRAY[{keys}],'{limits}',now()-interval '1 hour',now()+interval '1 hour');""", worker=False)

    def claim(item, cost, purpose="primary", request=0, **options):
        request = request or (ITEMS.index(item) + 1 if purpose == "primary" else 10 + ITEMS.index(item))
        return sql(f"SELECT public.pbhs_phase107_claim('{JOB}','{SOURCE}','{item}','{purpose}','{request:064x}',{cost});", **options)

    def receipt(item, *, purpose="primary", response="resp_fixture", priced=10_000_000,
                upper=10_000_000, readable=True, **options):
        identifier = "NULL" if response is None else f"'{response}'"
        calculate = f"{priced},{upper}" if response else "NULL,NULL"
        return sql(f"SELECT public.pbhs_phase107_settle('{item}','{purpose}',{str(response is not None).lower()},"
                   f"{str(readable and response is not None).lower()},{identifier},{calculate},repeat('c',64));", **options)

    def balance():
        return json.loads(sql("SELECT public.pbhs_phase107_balance();"))

    assert sql("SHOW server_version;", worker=False).startswith("17.11")
    sql(SQL.read_text(), worker=False)
    sql(HTTPS_SQL.read_text().replace("PHASE107_WORKER_DIGEST", hashlib.sha256(TOKEN.encode()).hexdigest()), worker=False)
    for role in ["anon", "authenticated", "memo_phase107_worker"]:
        sql("SELECT public.pbhs_phase107_balance();", role=role, failure="permission denied")
        claim(ITEMS[0], 1, role=role, failure="permission denied")
        receipt(ITEMS[0], role=role, failure="permission denied")
    for token in [None, "e" * 64]:
        sql("SELECT public.pbhs_phase107_balance();", token=token, failure="CREDIT_WORKER_DENIED")
        claim(ITEMS[0], 1, token=token, failure="CREDIT_WORKER_DENIED")
        receipt(ITEMS[0], token=token, failure="CREDIT_WORKER_DENIED")
    claim(ITEMS[0], 1, failure="CREDIT_SCOPE_DENIED")
    seed()
    assert balance()["pilot_remaining_nusd"] == 1_644_280_000
    assert balance()["phase107_remaining_nusd"] == 250_000_000
    claim(ITEMS[0], 1, "moderation", failure="CREDIT_PRIMARY_RECEIPT_REQUIRED")
    sql(f"SELECT public.pbhs_phase107_claim('{JOB}',repeat('z',64),'{ITEMS[1]}','primary',repeat('c',64),1);",
        failure="CREDIT_SCOPE_DENIED")
    sql("SET ROLE anon; SELECT memo_credit.balance();", worker=False, failure="permission denied")
    sql("DELETE FROM memo_credit.account;", failure="permission denied")
    sql(f"SELECT public.pbhs_phase107_claim('{JOB}','{SOURCE}','{ITEMS[0]}','primary','short',1);",
        failure="check constraint")
    claim(ITEMS[0], 250_000_001, failure="CREDIT_SCOPE_DENIED")
    sql(f"UPDATE memo_credit.account SET request_limits=jsonb_set(request_limits,ARRAY['{ITEMS[0]}','primary'],'100000000');",
        worker=False)
    claim(ITEMS[0], 100_000_001, failure="CREDIT_REQUEST_CAP_EXCEEDED")

    def concurrent(item):
        try:
            assert claim(item, 100_000_000) == "t"
            return item
        except AssertionError as error:
            assert "CREDIT_BUDGET_EXHAUSTED" in str(error), error
            return None

    with ThreadPoolExecutor(max_workers=5) as pool:
        admitted = [item for item in pool.map(concurrent, ITEMS) if item]
    assert len(admitted) == 2
    assert balance()["outstanding_nusd"] == 200_000_000
    claim(admitted[0], 1, failure="unique constraint")
    receipt(admitted[0], upper=100_000_001, failure="CREDIT_INVALID_SETTLEMENT")
    assert receipt(admitted[0]) == "t"
    assert balance()["phase107_remaining_nusd"] == 140_000_000
    receipt(admitted[0], response="resp_duplicate", failure="unique constraint")
    receipt(admitted[1], failure="unique constraint")
    assert receipt(admitted[1], response=None) == "t"
    state = balance()
    assert state["settled_upper_nusd"] == 165_720_000 and state["outstanding_nusd"] == 0
    assert state["uncertain_nusd"] == 100_000_000
    claim(admitted[1], 1, "moderation", failure="CREDIT_PRIMARY_RECEIPT_REQUIRED")
    claim(admitted[0], 1, "moderation", request=ITEMS.index(admitted[0])+1, failure="unique constraint")
    assert claim(admitted[0], 140_000_000, "moderation") == "t"
    unused = next(item for item in ITEMS if item not in admitted)
    claim(unused, 1, failure="CREDIT_BUDGET_EXHAUSTED")

    seed(settled=1_991_000_000, historical_headroom=0)
    assert claim(ITEMS[0], 9_000_000) == "t"
    claim(ITEMS[1], 1, failure="CREDIT_BUDGET_EXHAUSTED")
    assert balance()["outstanding_nusd"] == 9_000_000
    sql("UPDATE memo_credit.account SET expires_at=now()-interval '1 minute';", worker=False)
    claim(ITEMS[1], 1, failure="CREDIT_SCOPE_DENIED")
    # Reconnecting and running past expiry doesn't cancel a single liability.
    assert balance()["outstanding_nusd"] == 9_000_000
    assert receipt(ITEMS[0], priced=1_000_000, upper=1_000_000) == "t"
    assert balance()["pilot_remaining_nusd"] == 8_000_000

    seed()
    sql(f"BEGIN; SELECT public.pbhs_phase107_claim('{JOB}','{SOURCE}','{ITEMS[0]}','primary',repeat('d',64),100); ROLLBACK;")
    assert balance()["outstanding_nusd"] == 0
    assert claim(ITEMS[0], 100) == "t"
    assert balance()["outstanding_nusd"] == 100
    claim(ITEMS[0], 100, failure="unique constraint")
    sql(VERIFICATION_SQL.read_text(), worker=False)
    seed()
    claim(ITEMS[0], 50, "verification", request=101, failure="CREDIT_MODERATION_RECEIPT_REQUIRED")
    assert claim(ITEMS[0], 100) == "t"
    assert receipt(ITEMS[0], priced=40, upper=40) == "t"
    assert claim(ITEMS[0], 100, "moderation") == "t"
    claim(ITEMS[0], 50, "verification", request=101, failure="CREDIT_MODERATION_RECEIPT_REQUIRED")
    assert receipt(ITEMS[0], purpose="moderation", response="resp_review", priced=30, upper=30) == "t"
    assert claim(ITEMS[0], 50, "verification", request=101) == "t"
    assert receipt(ITEMS[0], purpose="verification", response="resp_verify", priced=20, upper=20) == "t"
    claim(ITEMS[0], 50, "verification", request=102, failure="unique constraint")
    assert balance()["phase107_commitment_nusd"] == 90
    history = sql("SELECT md5(jsonb_agg(to_jsonb(r) ORDER BY item,purpose)::text) FROM memo_credit.receipt r;", worker=False)
    sql(PHASE1013_SQL.read_text(), worker=False)
    assert sql("SELECT md5(jsonb_agg(to_jsonb(r) ORDER BY item,purpose)::text) FROM memo_credit.receipt r;", worker=False) == history
    assert balance()["phase107_remaining_nusd"] == 999_999_910
    assert balance()["pilot_remaining_nusd"] == 3_644_279_910
    sql("UPDATE memo_credit.account SET allowed_items=ARRAY(SELECT lpad(n::text,64,'0') FROM generate_series(1,30) n);", worker=False)
    sql("UPDATE memo_credit.account SET allowed_items=ARRAY(SELECT lpad(n::text,64,'0') FROM generate_series(1,31) n);",
        worker=False, failure="account_allowed_items_check")
    extra_item = f"{'30':0>64}"
    sql(f"UPDATE memo_credit.account SET request_limits=request_limits || jsonb_build_object('{extra_item}', jsonb_build_object('primary',100));",
        worker=False)
    claim(extra_item, 101, request=199, failure="CREDIT_REQUEST_CAP_EXCEEDED")
    assert claim(extra_item, 100, request=199) == "t"
    sql("SELECT public.pbhs_phase107_balance();", role="authenticated", failure="permission denied")
    seed(settled=3_991_000_000, historical_headroom=0)
    assert claim(ITEMS[0], 9_000_000) == "t"
    claim(ITEMS[1], 1, failure="CREDIT_BUDGET_EXHAUSTED")
    print("PASS: concurrent claims, two ceilings, rollback, reconnect, missing/uncertain receipts, expiry,")
    print("invalid entries, scope, permission denial, duplicate claim/dispatch/receipt, valid settlement release.")


if __name__ == "__main__":
    container = f"pbhs-phase107-test-{uuid.uuid4().hex[:12]}"
    started = command("run", "--rm", "-d", "--network", "none", "--name", container,
                      "-e", "POSTGRES_PASSWORD=synthetic-local-only", IMAGE)
    assert started.returncode == 0, started.stderr
    try:
        for _ in range(35):
            health = command("inspect", container, "--format", "{{.State.Health.Status}}")
            if health.returncode == 0 and health.stdout.strip() == "healthy":
                break
            time.sleep(1)
        else:
            raise RuntimeError("Disposable Postgres did not start")
        qualified(container)
    finally:
        command("stop", container)
