"""One hosted synthetic conversion through the deployed Teacher App."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from playwright.sync_api import sync_playwright

from engine.src.memo_engine.http import SupabaseRest
from engine.src.memo_engine.openai_credit import PBHS_URL
from engine.src.memo_engine.rolling_credit import StaffCreditRPC

APP = "https://pbhsvvi.github.io/PBHS_MEMO_CONVERTER/teacher-app/"
FIXTURE = Path(__file__).with_name("synthetic-handwritten-demo.pdf")
FINGERPRINT = "b0fe5ee67c628e290499d6d92723fb9b728fa0fedb791713ae08e511119e3beb"


def request(path, key, *, access=None, method="GET", body=None):
    headers = {"apikey": key}
    if access:
        headers["Authorization"] = f"Bearer {access}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        with urlopen(Request(f"{PBHS_URL}{path}", method=method, headers=headers,
                             data=None if body is None else json.dumps(body).encode()), timeout=25) as reply:
            data = reply.read()
            return reply.status, json.loads(data) if data and "json" in reply.headers.get("Content-Type", "") else data
    except HTTPError as error:
        return error.code, None


def create_staff(db, email, *, active):
    password = "Az7!" + secrets.token_urlsafe(24)
    existing = db._request_json("GET", f"/rest/v1/department_profiles?email=eq.{quote(email)}"
                                      "&select=user_id,display_name,role,active")
    if existing:
        if (len(existing) != 1 or existing[0]["display_name"] != "Disposable conversion qualification"
                or existing[0]["role"] != "teacher" or existing[0]["active"]):
            raise ValueError("Refusing to modify a non-disposable or active account")
        user = str(UUID(existing[0]["user_id"]))
        if db._request_json("GET", f"/rest/v1/jobs?user_id=eq.{user}&select=id&limit=1"):
            raise ValueError("The authorised disposable account already has a conversion")
        status, _ = request(f"/auth/v1/admin/users/{user}", db.secret, method="PUT", body={"password": password})
        if status != 200:
            raise ValueError("Could not reopen the unused synthetic account")
        db._request_json("PATCH", f"/rest/v1/department_profiles?user_id=eq.{user}", body={"active": active})
        return user, email, password
    status, identity = request("/auth/v1/admin/users", db.secret, method="POST",
                               body={"email": email, "password": password, "email_confirm": True})
    if status not in {200, 201}:
        raise ValueError("Synthetic identity creation failed")
    user = str(UUID(identity["id"]))
    try:
        db._request_json("POST", "/rest/v1/department_profiles", body={
            "user_id": user, "display_name": "Disposable conversion qualification",
            "email": email, "role": "teacher", "active": active, "must_change_password": False,
        })
    except Exception:
        request(f"/auth/v1/admin/users/{user}", db.secret, method="DELETE")
        raise
    return user, email, password


def sign_in(page, account):
    page.goto(APP)
    page.get_by_label("Email address", exact=True).fill(account[1])
    page.get_by_label("Password", exact=True).fill(account[2])
    page.get_by_role("button", name="Sign in", exact=True).click()


def run():
    db = SupabaseRest()
    email = os.environ["MEMO_LUNA_QUALIFICATION_EMAIL"]
    if (db.base != PBHS_URL or not re.fullmatch(r"phase1015-[a-f0-9]+@boyshigh\.com", email)
            or hashlib.sha256(FIXTURE.read_bytes()).hexdigest() != FINGERPRINT):
        raise ValueError("Qualification project, disposable identity, or fixture differs")
    key_text = Path("docs/phase7-5-review/index.html").read_text(encoding="utf-8")
    publishable = re.search(r"createClient\('https://njrqiurqljwtuqrvguhj\.supabase\.co','(sb_publishable_[^']+)'", key_text)[1]
    balance = StaffCreditRPC(db, os.environ["MEMO_LUNA_STAFF_WORKER_TOKEN"], None).balance()
    if (balance["phase107_remaining_nusd"] < 100_000_000 or balance["pilot_remaining_nusd"] < 100_000_000
            or balance["outstanding_nusd"] or balance["uncertain_nusd"]):
        raise ValueError("The qualification allowance is unavailable")
    accounts = []
    try:
        owner = create_staff(db, email, active=True)
        accounts.append(owner)
        other = create_staff(db, "phase1015-" + secrets.token_hex(7) + "@boyshigh.com", active=True)
        accounts.append(other)
        with sync_playwright() as browser_type:
            browser = browser_type.chromium.launch(channel="chrome")
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            sign_in(page, owner)
            page.get_by_role("button", name="Upload memo", exact=True).wait_for()
            print("Authenticated staff workspace opened in the live browser", flush=True)
            page.get_by_role("button", name="Upload memo", exact=True).click()
            page.locator('input[type="file"]').set_input_files(str(FIXTURE.resolve()))
            for label, value in (("Subject", "mathematics"), ("Form", "3"), ("Assessment type", "examination"),
                                 ("Term", "4"), ("Year", "2026"), ("Paper", "1"), ("Time allocation unit", "minutes")):
                page.get_by_label(re.compile("^" + label)).select_option(value)
            page.get_by_label("Time allocation value").fill("10")
            print("Browser selected the original synthetic source and filing fields", flush=True)
            with page.expect_response(lambda r: r.url.endswith("/functions/v1/dispatch-memo") and r.request.method == "POST") as dispatched:
                page.get_by_role("button", name="Upload and convert").click()
            assert dispatched.value.status == 202 or dispatched.value.status == 200
            job_id = str(UUID(dispatched.value.json()["job_id"]))
            job = db.get_job(job_id)
            assert job["user_id"] == owner[0] and job["attempt_count"] == 1
            print(f"Browser upload dispatched synthetic job {job_id}", flush=True)

            # Verify the job is private even while it is still being processed.
            login_code, session = request("/auth/v1/token?grant_type=password", publishable, method="POST",
                                          body={"email": other[1], "password": other[2]})
            assert login_code == 200
            access = session["access_token"]
            assert request(f"/rest/v1/jobs?id=eq.{job_id}&select=id", publishable, access=access) == (200, [])
            source_path = quote(job["source_path"], safe="/")
            assert request(f"/storage/v1/object/authenticated/memo-files/{source_path}", publishable, access=access)[0] in {400, 403, 404}
            assert request("/functions/v1/dispatch-memo", publishable, method="POST", access=access,
                           body={"job_id": job_id})[0] == 404
            db._request_json("PATCH", f"/rest/v1/department_profiles?user_id=eq.{other[0]}", body={"active": False})
            assert request("/rest/v1/jobs", publishable, method="POST", access=access, body={
                "id": str(uuid4()), "user_id": other[0], "status": "queued", "filing_contract_version": "1.0",
            })[0] == 403
            assert request("/functions/v1/dispatch-memo", publishable, method="POST", body={"job_id": job_id})[0] == 401
            print("Unauthenticated, inactive and cross-owner actions denied", flush=True)

            for _ in range(130):
                job = db.get_job(job_id)
                if job["status"] in {"complete", "needs_review", "failed", "failed_retryable"}:
                    break
                time.sleep(6)
            print(f"Durable outcome {job['status']} / {job['stage']} ({job.get('error_code') or 'none'})", flush=True)
            if job["status"] != "complete":
                raise ValueError("The synthetic conversion did not reach complete")
            root = f"{owner[0]}/{job_id}"
            canonical = db.download_json("memo-files", f"{root}/internal/canonical.json")
            render = db.download_json("memo-files", f"{root}/internal/render_validation.json")
            assert canonical["status"] == "render_ready" and canonical["totals"]["computed"] == 4
            assert render["passed"] and render["docx"]["preflight"]["passed"] and render["pdf"]["preflight"]["passed"]
            assert job["source_sha256"] == FINGERPRINT
            out_path = f"{root}/output/memo.pdf"
            assert request(f"/storage/v1/object/authenticated/memo-files/{quote(out_path, safe='/')}",
                           publishable, access=access)[0] in {400, 403, 404}
            for label, kind in (("Download Word", "docx"), ("Download PDF", "pdf")):
                with page.expect_download(timeout=45_000) as event:
                    page.get_by_role("button", name=label, exact=True).click(timeout=45_000)
                output = Path("synthetic-results") / f"synthetic-memo.{kind}"
                output.parent.mkdir(exist_ok=True)
                event.value.save_as(output)
                assert hashlib.sha256(output.read_bytes()).hexdigest() == render[kind]["sha256"]
            browser.close()
            print("4/4 marks, both preflights passed, two authenticated browser downloads matched.", flush=True)
    finally:
        for account in accounts:
            db._request_json("PATCH", f"/rest/v1/department_profiles?user_id=eq.{account[0]}", body={"active": False})


if __name__ == "__main__":
    try:
        run()
    except Exception as error:
        # Third-party browser and API errors can contain submitted input.
        print("Synthetic hosted qualification stopped:", type(error).__name__)
        raise SystemExit(1) from None
