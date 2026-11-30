"""Open a PBHS comparison archive with the local recipient key."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlencode

from engine.src.memo_engine.openai_credit import BUCKET, PBHS_URL


def retrieve(run, owner, metadata, workspace, openssl):
    name = metadata["archive"]
    if not re.fullmatch(r"phase10[789]-(?:evidence|comparison)\.json", name):
        raise ValueError("Unexpected private comparison filename")
    if not re.fullmatch(r"\d{1,20}", run) or not re.fullmatch(r"[0-9a-f-]{36}", owner):
        raise ValueError("Invalid private comparison scope")
    token = subprocess.run(
        [openssl, "pkeyutl", "-decrypt", "-inkey", str(workspace / "recipient.pem"),
         "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256"],
        input=base64.b64decode(metadata["sealed_download"], validate=True), capture_output=True, check=True,
    ).stdout.decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{120,440}", token):
        raise ValueError("Invalid private signing credential")
    query = urlencode({"token": token})
    url = f"{PBHS_URL}/storage/v1/object/sign/{BUCKET}/{owner}/phase108-comparisons/{run}/{name}?{query}"
    with urllib.request.urlopen(url, timeout=40) as reply:
        if not reply.url.startswith(f"{PBHS_URL}/"):
            raise ValueError("Unexpected comparison origin")
        data = base64.b64decode(json.load(reply)["zip_base64"], validate=True)
    if hashlib.sha256(data).hexdigest() != metadata["sha256"]:
        raise ValueError("Private archive checksum mismatch")
    output = workspace / run
    output.mkdir()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for entry in archive.infolist():
            relative = PurePosixPath(entry.filename)
            if not re.fullmatch(r"[A-Za-z0-9_.\-/]+", entry.filename) or relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Unexpected comparison member")
            target = output.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(archive.read(entry))
    return output


if __name__ == "__main__":
    try:
        run, owner, root, openssl = sys.argv[1:]
        print(retrieve(run, owner, json.load(sys.stdin), Path(root), openssl).resolve())
    except Exception as error:
        raise SystemExit(f"Private download failed ({type(error).__name__})") from None
