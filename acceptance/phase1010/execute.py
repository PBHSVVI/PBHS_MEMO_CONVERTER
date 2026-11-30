"""Run the ordinary worker against a private, local Supabase job."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from pathlib import Path

from acceptance.phase108.evidence import publish
from engine.src.memo_engine.cli import run_job
from engine.src.memo_engine.http import SupabaseRest
from engine.src.memo_engine.luna_conversion import SOURCE_ADMISSION_ARTIFACT, SourceGuidelineConverter
from engine.src.memo_engine.luna_trial import AUTHORIZATION_ENV, LunaTrial
from engine.src.memo_engine.openai_credit import BUCKET, PBHS_URL
from engine.src.memo_engine.phase103_replay import _bound_job
from engine.src.memo_engine.rolling_credit import Phase107CreditRPC


def main(mode):
    approved = SupabaseRest()
    if approved.base != PBHS_URL:
        raise ValueError("Invalid source and credit project")
    trial = LunaTrial.parse(os.environ[AUTHORIZATION_ENV])
    if mode == "redeliver":
        source_run = os.environ["MEMO_PHASE1010_ARCHIVE_RUN"]
        if not re.fullmatch(r"[0-9]{6,20}", source_run):
            raise ValueError("Invalid private run reference")
        archived = f"{trial.owner_id}/phase108-comparisons/{source_run}/phase109-comparison.json"
        envelope = approved.download_json(BUCKET, archived)
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(envelope["zip_base64"], validate=True))) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        state = json.loads(files["run-state.json"])
        upload = json.loads(files["upload.json"])
        if state["worker_exit_code"] == 0 or upload["job_id"] != os.environ["MEMO_PHASE1010_JOB"]:
            raise ValueError("Redelivery is restricted to the failed private trial")
        publish(approved, f"{trial.owner_id}/phase108-comparisons/{os.environ['GITHUB_RUN_ID']}",
                "phase109-comparison.json", files)
        print("Failed trial evidence delivered privately")
        return
    work = Path(os.environ["MEMO_PHASE1010_WORK"])
    if mode == "source":
        original_job = _bound_job(approved, trial)
        source = approved.download_object(BUCKET, original_job["source_path"])
        if hashlib.sha256(source).hexdigest() != trial.source_sha256:
            raise ValueError("Original source digest differs")
        (work / "source.pdf").write_bytes(source)
        (work / "source-name.txt").write_text(trial.source_name, encoding="utf-8")
        return
    if mode == "browser-evidence":
        files = {file.name: file.read_bytes() for file in work.glob("browser-*.png")}
        for path in ("browser-download.docx", "browser-download.pdf", "review.json", "browser-diagnostic.json"):
            if (work / path).is_file():
                files[path] = (work / path).read_bytes()
        if files:
            publish(approved, f"{trial.owner_id}/phase108-comparisons/{os.environ['GITHUB_RUN_ID']}2",
                    "phase109-comparison.json", files)
        print("Private browser evidence retained" if files else "Browser evidence was unavailable")
        return

    db = SupabaseRest()
    db.base = os.environ["MEMO_PHASE1010_LOCAL_URL"]
    db.secret = os.environ["MEMO_PHASE1010_LOCAL_ADMIN"]
    if db.base != "http://127.0.0.1:54321":
        raise ValueError("The job store is outside the isolated loopback stack")
    job_id = os.environ["MEMO_PHASE1010_JOB"]
    original = db.get_job(job_id)
    upload = json.loads((work / "upload.json").read_bytes())
    attempt = 2 if mode == "recheck" else 1
    if original["id"] != upload["job_id"] or original["status"] != "dispatched" or original["attempt_count"] != attempt:
        raise ValueError("Isolated teacher upload proof is missing")
    saved_run = os.environ.get("MEMO_PHASE1013_REPLAY_RUN")
    if saved_run:
        from acceptance.phase1010.rehearsal import SavedReviewConverter
        if os.environ.get("OPENAI_API_KEY") or os.environ.get("MEMO_PHASE107_WORKER_TOKEN"):
            raise ValueError("The saved browser rehearsal cannot receive inference credentials")
        credit, before = None, None
        converter = SavedReviewConverter(approved, trial, job_id, saved_run)
    else:
        credit = Phase107CreditRPC(approved, os.environ["MEMO_PHASE107_WORKER_TOKEN"])
        before = credit.balance()
        if (before["outstanding_nusd"] or before["uncertain_nusd"] or (mode != "recheck" and
                min(before["phase107_remaining_nusd"], before["pilot_remaining_nusd"]) < 803_210_875)):
            raise ValueError("Isolated credit preflight did not pass")
        examples = json.loads(base64.b64decode(os.environ["MEMO_PHASE108_GOLD_EXAMPLES"], validate=True))
        converter = SourceGuidelineConverter(job_id=job_id, trial=trial, credit_db=approved, env=os.environ, examples=examples)
    log = work / f"{mode}.log"
    with log.open("w", encoding="utf-8") as output:
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            try:
                result = run_job(job_id, db=db, source_converter=converter)
            except Exception as error:
                print("Worker stopped at", type(error).__name__)
                result = 1
    finish = db.get_job(job_id)
    (work / "job-status").write_text(finish["status"], encoding="utf-8")
    details = {"status": finish["status"], "stage": finish["stage"], "error_code": finish.get("error_code"),
               "before_credit": before, "after_credit": credit.balance() if credit else None, "worker_exit_code": result,
               "saved_response_rehearsal": bool(saved_run)}
    files = {"upload.json": (work / "upload.json").read_bytes(), "worker.log": log.read_bytes()}
    if (work / "browser-upload.png").is_file():
        files["browser-upload.png"] = (work / "browser-upload.png").read_bytes()
    if mode == "recheck":
        files["review.json"] = (work / "review.json").read_bytes()
    prefix = f"{original['user_id']}/{job_id}"
    for name in ("canonical", "validation", "render_validation", "normalized", "structure",
                 "visual/evidence", f"source-guidelines/{SOURCE_ADMISSION_ARTIFACT}"):
        try:
            data = db.download_object(BUCKET, f"{prefix}/internal/{name}.json")
        except RuntimeError:
            continue
        evidence_name = "source-guidelines/admission" if name.startswith("source-guidelines/") else name
        files[f"{evidence_name}.json"] = data
    for name in ("memo.docx", "memo.pdf"):
        if finish["status"] == "complete":
            files[name] = db.download_object(BUCKET, f"{prefix}/output/{name}")
    rows = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}",
                            body={"prefix": f"{prefix}/internal/source-guidelines", "limit": 200})
    for row in rows:
        name = row["name"]
        if name.endswith(("-primary.json", "-moderation.json", "-verification.json", "-receipt.json")):
            files[f"provider/{name}"] = db.download_object(BUCKET, f"{prefix}/internal/source-guidelines/{name}")
    details["computed_marks"] = json.loads(files["canonical.json"])["totals"]["computed"] if "canonical.json" in files else None
    files["run-state.json"] = json.dumps(details)
    run_id = os.environ['GITHUB_RUN_ID'] + ("1" if mode == "recheck" else "")
    destination = f"{trial.owner_id}/phase108-comparisons/{run_id}"
    details["private_archive_sha256"] = publish(approved, destination, "phase109-comparison.json", files)
    print("Phase 10.13 summary " + json.dumps(details, sort_keys=True))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as error:
        print("Isolated qualification blocked (" + type(error).__name__ + ")")
        raise SystemExit(1) from None
