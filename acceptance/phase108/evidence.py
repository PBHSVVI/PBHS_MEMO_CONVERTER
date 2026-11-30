"""Private, time-limited delivery through the existing PBHS Storage service."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from engine.src.memo_engine.http import SupabaseRest
from engine.src.memo_engine.openai_credit import BUCKET, PBHS_URL
from engine.src.memo_engine.phase103_replay import _bound_job
from engine.src.memo_engine.luna_trial import AUTHORIZATION_ENV, LunaTrial


PRIOR_RUN = "46434373528"


def publish(db, prefix, filename, files):
    """Return the archive checksum. Only the local recipient can open the signed link."""
    if db.base != PBHS_URL or not re.fullmatch(r"[0-9a-f-]{36}/phase108-comparisons/\d+", prefix):
        raise ValueError("Private delivery is outside the approved PBHS comparison scope")
    public_key = base64.b64decode(os.environ["MEMO_PHASE108_EXPORT_PUBLIC_KEY"], validate=True)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        for name, body in files.items():
            target.writestr(name, body)
    data = archive.getvalue()
    envelope = json.dumps({"zip_base64": base64.b64encode(data).decode("ascii")}).encode()
    if len(envelope) > 50_000_000:
        raise ValueError("The private comparison exceeds the existing Storage upload limit")
    path = f"{prefix}/{filename}"
    db.upload_object(BUCKET, path, envelope, content_type="application/json", upsert=False)
    signing = db._request_json("POST", f"/storage/v1/object/sign/{BUCKET}/{quote(path)}", body={"expiresIn": 1200})
    signed = urlsplit(signing["signedURL"])
    if signed.scheme or signed.netloc or signed.path != f"/object/sign/{BUCKET}/{path}":
        raise ValueError("Unexpected Storage signing path")
    token = parse_qs(signed.query).get("token", [])
    if len(token) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]{120,440}", token[0]):
        raise ValueError("Unexpected Storage signing credential")
    with tempfile.TemporaryDirectory() as temp:
        key = Path(temp, "recipient.pem")
        key.write_bytes(public_key)
        sealed = subprocess.run(
            ["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", str(key), "-pkeyopt",
             "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256"],
            input=token[0].encode(), capture_output=True, check=True,
        ).stdout
    checksum = hashlib.sha256(data).hexdigest()
    manifest = {"archive": filename, "sha256": checksum}
    metadata = {**manifest, "sealed_download": base64.b64encode(sealed).decode("ascii")}
    db._request_bytes(
        "POST", f"/storage/v1/object/{BUCKET}/{prefix}/delivery.json",
        body=json.dumps(manifest).encode(), content_type="application/json",
        extra_headers={"x-upsert": "false", "x-metadata": base64.b64encode(json.dumps(metadata).encode()).decode()},
    )
    return checksum


def prior_evidence():
    db = SupabaseRest()
    trial = LunaTrial.parse(os.environ[AUTHORIZATION_ENV])
    _bound_job(db, trial)
    original = f"{trial.owner_id}/phase107-comparisons/{PRIOR_RUN}"
    entries = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}", body={"prefix": original, "limit": 30})
    names = [r["name"] for r in entries if re.fullmatch(r"[0-9a-f]{64}-(primary|moderation|review)\.json", r["name"])]
    if sum(name.endswith("-primary.json") for name in names) != 5 or sum(name.endswith("-moderation.json") for name in names) != 1:
        raise ValueError("Phase 10.7 proposal inventory differs from the recorded run")
    files = {name: db.download_object(BUCKET, f"{original}/{name}") for name in sorted(names)}
    prefix = f"{trial.owner_id}/phase108-comparisons/{os.environ['GITHUB_RUN_ID']}"
    return {"archived_responses": len(files), "sha256": publish(db, prefix, "phase107-evidence.json", files)}


if __name__ == "__main__":
    try:
        print("Prior private comparison packaged " + json.dumps(prior_evidence(), sort_keys=True))
    except Exception as error:
        raise SystemExit(f"Private comparison delivery failed ({type(error).__name__})") from None
