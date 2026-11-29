from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import UUID

from PIL import Image, ImageDraw, ImageFont

from .ai_router import ProviderError
from .http import SupabaseRest
from .ingestion import validate_source_path
from .luna_trial import AUTHORIZATION_ENV, BINDING_PATH, LunaTrial, LunaTrialFailure
from .openai_adapter import OpenAIInterpreter, check_model_access
from .openai_credit import BUCKET, CreditLedger, credit_eligible, require_trial_capacity
from .provider_fabric import (
    PRIVACY_SYNTHETIC_TEST, TASK_VISUAL_INTERPRETATION, ProviderTaskRequest,
    default_provider_registry, provider_ineligibility_reason,
)
from .visual_evidence import (
    _render_regions, _vision_schema, spatial_visual_groups, validate_visual_response,
    visual_checkpoint_is_compatible, visual_system_prompt,
)


def _synthetic_crop() -> bytes:
    image = Image.new("RGB", (880, 480), "white")
    draw = ImageDraw.Draw(image)
    ink = "#253366"
    try:
        font = ImageFont.truetype("DejaVuSans-Oblique.ttf", 33)
    except OSError:
        font = ImageFont.load_default(size=33)
    draw.text((32, 26), "Question 1.1", font=font, fill="black")
    draw.text((48, 100), "P(A) = 3/5 = 0.6", font=font, fill=ink)
    draw.line([(145, 300), (318, 228), (438, 191)], fill=ink, width=4)
    draw.line([(145, 300), (316, 350), (438, 392)], fill=ink, width=4)
    draw.text((248, 206), "0.6", font=font, fill=ink)
    draw.text((248, 350), "0.4", font=font, fill=ink)
    draw.text((452, 163), "A", font=font, fill=ink)
    draw.text((452, 371), "not A", font=font, fill=ink)
    data = io.BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


def qualify() -> dict:
    interpreter = OpenAIInterpreter(CreditLedger(SupabaseRest(), synthetic=True), os.environ)
    spec = default_provider_registry()["openai"]
    if provider_ineligibility_reason(spec, task_type=TASK_VISUAL_INTERPRETATION,
                                     privacy_classification=PRIVACY_SYNTHETIC_TEST):
        raise ProviderError("OPENAI_SYNTHETIC_POLICY_BLOCKED", "The synthetic route is ineligible.")
    crop = _synthetic_crop()
    digest = hashlib.sha256(crop).hexdigest()
    request = ProviderTaskRequest(
        task_type=TASK_VISUAL_INTERPRETATION, region_id="synthetic/1.1.png",
        current_question_owner="1.1", source_question="1.1", source_page=1,
        source_digest=digest, crop_digest=digest, crop_bytes=crop, crop_mime_type="image/png",
        interpretation_schema_version="1.0", task_prompt_version="synthetic-phase85-v1",
        privacy_classification=PRIVACY_SYNTHETIC_TEST,
        prompt=visual_system_prompt() + '\nKnown question anchors: ["1.1"]. Read the separate blue working and probability tree. Question heading only is printed.',
        response_schema=_vision_schema(1),
    )
    result = interpreter.visual(request, spec, time.monotonic() + 90, 1, time.monotonic)
    bounds = [0, 0, 880, 480]
    page_bounds = [0, 0, 1000, 900]
    evidence = validate_visual_response(result.normalized_result, {
        "page": 1, "asset_path": request.region_id, "question_refs": ["1.1"],
        "page_bbox": page_bounds, "render_bbox": bounds, "owned_bbox": bounds, "printed_text": "Question 1.1",
    })["evidence"]
    answers = " ".join(row["transcription"] for row in evidence if row.get("effective") and row["kind"] in {"answer", "answer_working"})
    tree = " ".join(row["transcription"] for row in evidence if row.get("effective") and row["kind"] == "diagram_entry")
    groups = spatial_visual_groups(evidence, [{
        "page": 1, "path": request.region_id, "sha256": digest, "size_bytes": len(crop),
        "pixel_width": 880, "pixel_height": 480, "question_refs": ["1.1"],
        "page_bbox": page_bounds, "render_bbox": bounds, "owned_bbox": bounds,
        "preservation_method": "source_crop",
    }])
    if not (re.search(r"0[.,]6\b", answers) and re.search(r"0[.,]6\b", tree) and re.search(r"0[.,]4\b", tree)
            and any(group["reliable"] and group["asset"]["sha256"] == digest for group in groups)
            and hashlib.sha256(request.crop_bytes).hexdigest() == digest):
        raise ProviderError("OPENAI_SYNTHETIC_EVIDENCE_MISMATCH", "The synthetic answer or diagram did not match the source.")
    semantic = interpreter.semantic([{"candidate_id": "sample", "source_shorthand": "M", "descriptor": "Correct method"}])
    if semantic.results[0]["semantic_type"] != "method" or semantic.results[0]["band"] != "green":
        raise ProviderError("OPENAI_SYNTHETIC_SEMANTIC_MISMATCH", "The synthetic marking point was not classified correctly.")
    return {
        "visual": {"model": result.model_id, "latency_ms": result.latency_ms, "usage": result.usage, "quota": result.quota},
        "semantic": {"model": semantic.model, "latency_ms": semantic.elapsed_ms, "usage": semantic.usage},
        "production_schema_passed": True, "source_crop_unchanged": True,
    }


def inspect_trial_recovery(db: SupabaseRest, trial: LunaTrial) -> dict:
    """Inspect the bound failure privately, returning only coverage and geometry."""
    binding = db.download_json(BUCKET, BINDING_PATH)
    job_id = str(UUID(binding["job_id"]))
    job = db.get_job(job_id)
    trial.require_source(db, job, job.get("source_sha256"), now=datetime.now(UTC))
    if (binding != {"job_id": job_id, "owner_id": trial.owner_id, "source_sha256": trial.source_sha256}
            or (job["status"], job["stage"], job["error_code"])
            != ("failed_retryable", "luna_provider_failed", "VISUAL_COORDINATES_INVALID")):
        raise ValueError("The bound job is outside the expected recovery state")
    corrections = db._request_json("GET", f"/rest/v1/corrections?job_id=eq.{job_id}&select=id&limit=1")
    if corrections != []:
        raise ValueError("The supervised trial already has a teacher correction")
    source = db.download_object(BUCKET, validate_source_path(job))
    if hashlib.sha256(source).hexdigest() != trial.source_sha256:
        raise ValueError("The original source digest differs")
    job_prefix = f"{trial.owner_id}/{job_id}"
    normalized = db.download_json(BUCKET, f"{job_prefix}/internal/normalized.json")
    saved, checkpoint = (
        db.download_json(BUCKET, f"{job_prefix}/internal/visual/{name}")
        for name in ("evidence.json", "evidence.checkpoint.json")
    )
    if any(
        record.get("job_id") != job_id or not visual_checkpoint_is_compatible(record, trial.source_sha256)
        for record in (saved, checkpoint)
    ):
        raise ValueError("The saved visual generation is outside the approved source scope")
    regions = {row["asset_path"]: row for row in _render_regions(source, normalized)}
    assets = {row["path"]: row for row in saved["assets"]}
    if not assets or assets.keys() != regions.keys():
        raise ValueError("The rendered region inventory differs")

    def verify_crop(ref: str) -> None:
        region, old = regions[ref], assets[ref]
        blob = db.download_object(BUCKET, f"{job_prefix}/{ref}")
        if (hashlib.sha256(blob).hexdigest() != old["sha256"]
                or hashlib.sha256(region["image_bytes"]).hexdigest() != old["sha256"]
                or any(old[key] != region[key] for key in ("page_bbox", "pixel_width", "pixel_height"))):
            raise ValueError("A rendered region differs from the retained original")

    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(verify_crop, regions))
    if any(row.get("provider") != "openai" for row in saved.get("provider_attempts", [])
           if row.get("status") in {"success", "failed"}):
        raise ValueError("An unexpected provider appeared in the trial")
    failure, = [row for row in saved["runs"] if row.get("error_code") == job["error_code"]]
    first = assets[failure["rendered_asset_ref"]]
    return {
        "verified_rasters": len(assets),
        "failed_page": failure["page"],
        "saved_failed_render_bbox": first["render_bbox"],
        "corrected_failed_render_bbox": regions[first["path"]]["render_bbox"],
        "pixel_dimensions": [first["pixel_width"], first["pixel_height"]],
        "saved_successful_checkpoints": sum(row.get("success") is True for row in checkpoint["runs"]),
        "saved_provider_responses": len(checkpoint.get("coordinate_responses") or []),
        "fallback_attempts": 0,
    }


def main() -> int:
    try:
        check_model_access(os.environ)
        print("Luna catalogue access verified. Metadata check used zero inference calls.")
        if sys.argv[1:] == ["--synthetic"]:
            print(json.dumps(qualify(), sort_keys=True))
        if sys.argv[1:] in (["--trial-access"], ["--trial-recovery"]):
            trial = LunaTrial.parse(os.environ.get(AUTHORIZATION_ENV, ""))
            trial.require_active(datetime.now(UTC))
            if (not credit_eligible(os.environ)
                    or os.environ.get("MEMO_OPENAI_ENABLED") != "true"
                    or os.environ.get("MEMO_OPENAI_SCHOOL_PRIVATE_APPROVED") != "true"):
                raise LunaTrialFailure("LUNA_TRIAL_ROUTE_BLOCKED", "The approved production Luna policy is unavailable.")
            db = SupabaseRest()
            if sys.argv[1:] == ["--trial-recovery"]:
                capacity = require_trial_capacity(db)
                print("Luna trial recovery inspection " + json.dumps(inspect_trial_recovery(db, trial), sort_keys=True))
                print("Luna trial ledger " + json.dumps(capacity, sort_keys=True))
                return 0
            capacity = require_trial_capacity(db, unstarted=True)
            entries = db._request_json("POST", f"/storage/v1/object/list/{BUCKET}", body={
                "prefix": BINDING_PATH.rsplit("/", 1)[0], "limit": 100, "offset": 0,
            })
            if not isinstance(entries, list) or any(row.get("name") == "phase101a.json" for row in entries):
                raise LunaTrialFailure("LUNA_TRIAL_ALREADY_BOUND", "The single-job trial is no longer unclaimed.")
            print("Luna trial preflight " + json.dumps(capacity, sort_keys=True))
    except LunaTrialFailure as error:
        print(json.dumps({"trial_error": error.code}))
        return 1
    except ProviderError as error:
        print(json.dumps({"phase85_error": error.code, "http_status": error.http_status}))
        return 1
    except Exception:
        print('Phase 8.5 check failed before a safe result was available.')
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
