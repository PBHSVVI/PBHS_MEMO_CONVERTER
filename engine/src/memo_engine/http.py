from __future__ import annotations

import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any


class SupabaseRest:
    """Small server-side Supabase REST/Storage client for the hosted worker."""

    def __init__(self) -> None:
        self.base = os.environ["SUPABASE_URL"].rstrip("/")
        self.secret = os.environ["SUPABASE_SECRET_KEY"]

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        prefer: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> bytes:
        headers = {"apikey": self.secret}
        if body is not None:
            headers["Content-Type"] = content_type or "application/octet-stream"
        if prefer:
            headers["Prefer"] = prefer
        if extra_headers:
            headers.update(extra_headers)

        req = urllib.request.Request(
            f"{self.base}{path}",
            data=body,
            method=method,
            headers=headers,
        )

        try:
            with urllib.request.urlopen(req, timeout=90) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read(512).decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Supabase HTTP {exc.code} for {method} {path}: {detail}"
            ) from exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: Any | None = None,
        prefer: str | None = None,
    ) -> Any:
        raw = self._request_bytes(
            method,
            path,
            body=None if body is None else json.dumps(body).encode("utf-8"),
            content_type="application/json",
            prefer=prefer,
        )
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def get_job(self, job_id: str) -> dict[str, Any]:
        encoded = urllib.parse.quote(job_id, safe="")
        rows = self._request_json(
            "GET",
            f"/rest/v1/jobs?id=eq.{encoded}&select=*",
        )
        if not isinstance(rows, list) or len(rows) != 1:
            raise RuntimeError("Job not found or not unique")
        return rows[0]

    def find_reusable_semantic_jobs(
        self,
        *,
        user_id: str,
        source_sha256: str,
        exclude_job_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        user_q = urllib.parse.quote(user_id, safe="")
        sha_q = urllib.parse.quote(source_sha256, safe="")
        exclude_q = urllib.parse.quote(exclude_job_id, safe="")
        rows = self._request_json(
            "GET",
            (
                "/rest/v1/jobs"
                f"?user_id=eq.{user_q}"
                f"&source_sha256=eq.{sha_q}"
                f"&id=neq.{exclude_q}"
                "&select=id,status,stage,engine_version,updated_at"
                "&order=updated_at.desc"
                f"&limit={max(1, min(int(limit), 25))}"
            ),
        )
        if not isinstance(rows, list):
            return []

        reusable_stages = {
            "phase4_semantic_interpreted",
            "phase5_canonicalized",
            "phase5_render_ready",
            "complete",
        }
        return [
            row
            for row in rows
            if isinstance(row, dict)
            and row.get("stage") in reusable_stages
            and row.get("status") in {"needs_review", "failed_retryable", "complete"}
        ]

    def download_json(self, bucket: str, object_path: str) -> Any:
        raw = self.download_object(bucket, object_path)
        return json.loads(raw.decode("utf-8"))

    def patch_job(
        self,
        job_id: str,
        expected_status: str,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        encoded = urllib.parse.quote(job_id, safe="")
        status = urllib.parse.quote(expected_status, safe="")
        rows = self._request_json(
            "PATCH",
            f"/rest/v1/jobs?id=eq.{encoded}&status=eq.{status}",
            body=values,
            prefer="return=representation",
        )
        if not isinstance(rows, list) or len(rows) != 1:
            raise RuntimeError("Job transition rejected")
        return rows[0]

    def add_event(
        self,
        job: dict[str, Any],
        event_type: str,
        stage: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self._request_json(
            "POST",
            "/rest/v1/job_events",
            body={
                "job_id": job["id"],
                "user_id": job["user_id"],
                "event_type": event_type,
                "stage": stage,
                "payload": payload or {},
            },
        )

    def fail_unclaimed_dispatch(self, job: dict[str, Any], values: dict[str, Any]) -> dict | None:
        # Require the same dispatch even if a concurrent request has already
        # recovered and retried this job back into dispatched/dispatch.
        filters = urllib.parse.urlencode({
            "id": f"eq.{job['id']}",
            "status": "eq.dispatched",
            "stage": "eq.dispatch",
            "attempt_count": f"eq.{job['attempt_count']}",
            "dispatched_at": f"eq.{job['dispatched_at']}",
            "started_at": "is.null" if job["started_at"] is None else f"eq.{job['started_at']}",
        })
        rows = self._request_json(
            "PATCH", f"/rest/v1/jobs?{filters}", body=values, prefer="return=representation"
        )
        return rows[0] if isinstance(rows, list) and len(rows) == 1 else None

    def upsert_paper_library_summary(self, summary: dict[str, Any]) -> None:
        self._request_json(
            "POST",
            "/rest/v1/paper_library_summary?on_conflict=job_id",
            body=summary,
            prefer="resolution=merge-duplicates,return=minimal",
        )

    def add_exceptions(
        self,
        job: dict[str, Any],
        exceptions: list[dict[str, Any]],
    ) -> None:
        if not exceptions:
            return
        rows = []
        for item in exceptions:
            rows.append({
                "job_id": job["id"],
                "user_id": job["user_id"],
                "level": item["level"],
                "category": item["category"],
                "affected_id": item.get("affected_id"),
                "message": item["message"],
                "suggestions": item.get("suggestions", []),
                "status": "open",
            })
        self._request_json(
            "POST",
            "/rest/v1/exceptions",
            body=rows,
        )


    def get_confirmed_corrections(self, job_id: str) -> list[dict[str, Any]]:
        job_q = urllib.parse.quote(job_id, safe="")
        rows = self._request_json(
            "GET",
            (
                "/rest/v1/corrections"
                f"?job_id=eq.{job_q}"
                "&confirmation_status=eq.confirmed"
                "&select=id,job_id,user_id,exception_id,input_kind,typed_text,storage_path,display_text,proposed_patch,confirmation_status,created_at,confirmed_at,applied_at"
                "&order=confirmed_at.asc,id.asc"
            ),
        )
        return rows if isinstance(rows, list) else []

    def supersede_unresolved_exceptions(self, job_id: str) -> None:
        job_q = urllib.parse.quote(job_id, safe="")
        for status_value in ("open", "awaiting_reinterpretation", "awaiting_confirmation"):
            status_q = urllib.parse.quote(status_value, safe="")
            self._request_json(
                "PATCH",
                f"/rest/v1/exceptions?job_id=eq.{job_q}&status=eq.{status_q}",
                body={
                    "status": "superseded",
                    "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                },
                prefer="return=minimal",
            )

    def replace_unresolved_exception_generation(
        self,
        job: dict[str, Any],
        exceptions: list[dict[str, Any]],
    ) -> None:
        """Publish one computed review generation without risking an empty queue.

        New rows are inserted first. Only after that succeeds are older active
        rows superseded. If publication fails, the previous usable generation
        remains active; if supersession fails, both generations remain
        recoverable and the logical UI key still deduplicates them.
        """
        rows: list[dict[str, Any]] = []
        new_ids: list[str] = []
        for item in exceptions:
            exception_id = str(uuid.uuid4())
            new_ids.append(exception_id)
            rows.append({
                "id": exception_id,
                "job_id": job["id"],
                "user_id": job["user_id"],
                "level": item["level"],
                "category": item["category"],
                "affected_id": item.get("affected_id"),
                "message": item["message"],
                "suggestions": item.get("suggestions", []),
                "status": "open",
            })

        if rows:
            self._request_json("POST", "/rest/v1/exceptions", body=rows)

        job_q = urllib.parse.quote(str(job["id"]), safe="")
        exclude = ""
        if new_ids:
            exclude = "&id=not.in.(" + ",".join(
                urllib.parse.quote(value, safe="-") for value in new_ids
            ) + ")"
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for status_value in ("open", "awaiting_reinterpretation", "awaiting_confirmation"):
            status_q = urllib.parse.quote(status_value, safe="")
            self._request_json(
                "PATCH",
                (
                    f"/rest/v1/exceptions?job_id=eq.{job_q}"
                    f"&status=eq.{status_q}{exclude}"
                ),
                body={"status": "superseded", "updated_at": now},
                prefer="return=minimal",
            )

    def mark_corrections_applied(self, correction_ids: list[str], applied_at: str) -> None:
        for correction_id in correction_ids:
            cid_q = urllib.parse.quote(correction_id, safe="")
            self._request_json(
                "PATCH",
                f"/rest/v1/corrections?id=eq.{cid_q}&confirmation_status=eq.confirmed&applied_at=is.null",
                body={"applied_at": applied_at, "updated_at": applied_at},
                prefer="return=minimal",
            )

    def download_object(self, bucket: str, object_path: str) -> bytes:
        bucket_q = urllib.parse.quote(bucket, safe="")
        path_q = urllib.parse.quote(object_path, safe="/")
        return self._request_bytes(
            "GET",
            f"/storage/v1/object/{bucket_q}/{path_q}",
        )

    def upload_object(
        self,
        bucket: str,
        object_path: str,
        data: bytes,
        *,
        content_type: str,
        upsert: bool = True,
    ) -> None:
        bucket_q = urllib.parse.quote(bucket, safe="")
        path_q = urllib.parse.quote(object_path, safe="/")
        self._request_bytes(
            "POST",
            f"/storage/v1/object/{bucket_q}/{path_q}",
            body=data,
            content_type=content_type,
            extra_headers={"x-upsert": "true" if upsert else "false"},
        )

    def upload_json(
        self,
        bucket: str,
        object_path: str,
        value: Any,
        *,
        upsert: bool = True,
    ) -> None:
        data = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.upload_object(
            bucket,
            object_path,
            data,
            content_type="application/json",
            upsert=upsert,
        )
