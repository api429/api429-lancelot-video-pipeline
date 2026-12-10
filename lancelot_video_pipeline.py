#!/usr/bin/env python3
"""API429 Lancelot Video (`lancelot-video`) CLI and Python pipeline module.

Zero-dependency Python 3.10+ stdlib client and offline validator for generating
10-second 720p clips with native audio in 9:16 (Reels/Shorts) and 16:9
(YouTube/ads) formats via API429:
  - Create job: POST https://gateway.api429.com/v1/videos/generations
  - Poll job:   GET  https://gateway.api429.com/v1/videos/generations/{id}

Supports:
  - Text-to-video, image-to-video (start frame), reference-guided (up to 10
    reference images), and first+last frame transitions.
  - Strict request payload and URL validation before any network call.
  - Exact Decimal batch budget estimation at promo ($0.01/clip) and post-promo
    ($0.02/clip) flat rates.
  - HTTP 429 Retry-After / exponential backoff and bounded polling timeout with
    injectable opener for 100% offline deterministic testing.
  - Automatic terminal failure / refund status handling.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
import io
import json
import os
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

MODEL_ID = "lancelot-video"
API_BASE_URL = "https://gateway.api429.com"
GENERATIONS_ENDPOINT = f"{API_BASE_URL}/v1/videos/generations"

VALID_ASPECT_RATIOS: frozenset[str] = frozenset({"16:9", "9:16"})
MAX_REFERENCE_IMAGES = 10

PROMO_RATE_USD = Decimal("0.01")
POST_PROMO_RATE_USD = Decimal("0.02")

TERMINAL_SUCCESS_STATUSES: frozenset[str] = frozenset({"completed", "succeeded"})
TERMINAL_FAILURE_STATUSES: frozenset[str] = frozenset(
    {"failed", "cancelled", "canceled", "ambiguous"}
)
ACTIVE_JOB_STATUSES: frozenset[str] = frozenset(
    {"queued", "pending", "processing", "in_progress", "running"}
)

_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_DATA_IMAGE_PATTERN = re.compile(
    r"^data:image/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]+$"
)
_CONTROL_OR_SPACE_PATTERN = re.compile(r"[\s\x00-\x1f\x7f]")


@dataclass(frozen=True)
class BatchCostEstimate:
    """Exact USD cost estimate for completed `lancelot-video` clips."""

    clip_count: int
    promo_rate_usd: Decimal
    post_promo_rate_usd: Decimal
    promo_total_usd: Decimal
    post_promo_total_usd: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_count": self.clip_count,
            "promo_rate_usd": str(self.promo_rate_usd),
            "post_promo_rate_usd": str(self.post_promo_rate_usd),
            "promo_total_usd": str(self.promo_total_usd),
            "post_promo_total_usd": str(self.post_promo_total_usd),
        }


@dataclass(frozen=True)
class VideoJobResult:
    """Normalized terminal result from polling a `lancelot-video` job."""

    job_id: str
    model: str
    status: str
    ok: bool
    refunded: bool
    video_url: str | None
    polls: int
    retries_429: int
    error: str | None
    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "model": self.model,
            "status": self.status,
            "ok": self.ok,
            "refunded": self.refunded,
            "video_url": self.video_url,
            "polls": self.polls,
            "retries_429": self.retries_429,
            "error": self.error,
        }


def validate_media_url(raw_url: str, *, field_name: str = "url") -> str:
    """Validate that a frame or reference URL is a safe https:// URL or image data URI."""
    if not isinstance(raw_url, str):
        raise ValueError(f"{field_name} must be a string.")
    cleaned = raw_url.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty https:// URL or image data URI.")
    if cleaned != raw_url or _CONTROL_OR_SPACE_PATTERN.search(cleaned):
        raise ValueError(f"{field_name} must not contain whitespace or control characters.")

    if cleaned.startswith("data:"):
        if not _DATA_IMAGE_PATTERN.fullmatch(cleaned):
            raise ValueError(
                f"{field_name} data URI must be a valid base64 image (data:image/<type>;base64,...)."
            )
        return cleaned

    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme != "https":
        raise ValueError(
            f"{field_name} must use https:// or data:image/...;base64,... (got scheme '{parsed.scheme or 'none'}')."
        )
    if not parsed.hostname:
        raise ValueError(f"{field_name} must include a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain embedded userinfo credentials.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} contains an invalid port.") from exc

    return cleaned


def validate_https_endpoint(raw_url: str, *, field_name: str = "endpoint") -> str:
    """Validate an HTTPS API endpoint URL."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError(f"{field_name} must be a non-empty HTTPS URL.")
    if _CONTROL_OR_SPACE_PATTERN.search(raw_url):
        raise ValueError(f"{field_name} must not contain whitespace or control characters.")
    parsed = urllib.parse.urlsplit(raw_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"{field_name} must be an https:// URL with a valid hostname.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain embedded credentials.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} contains an invalid port.") from exc
    return raw_url.rstrip("/")


def validate_job_id(job_id: str) -> str:
    """Validate a video generation job identifier before interpolating into GET paths."""
    if not isinstance(job_id, str) or not _JOB_ID_PATTERN.fullmatch(job_id):
        raise ValueError(
            "job_id must be 1..200 characters matching [A-Za-z0-9_.:-]."
        )
    return job_id


def _validate_api_key(api_key: str) -> str:
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("API429_API_KEY must be a non-empty string.")
    if any(ch in api_key for ch in ("\r", "\n")):
        raise ValueError("API429_API_KEY must not contain CR/LF characters.")
    return api_key.strip()


def build_generation_payload(
    *,
    prompt: str,
    aspect_ratio: str = "9:16",
    image_url: str | None = None,
    reference_images: Sequence[str] | None = None,
    last_frame_url: str | None = None,
    model: str = MODEL_ID,
) -> dict[str, Any]:
    """Build and validate a JSON payload for POST /v1/videos/generations."""
    if model != MODEL_ID:
        raise ValueError(f"Unsupported model '{model}'. Expected '{MODEL_ID}'.")

    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt must be a non-empty string.")
    cleaned_prompt = prompt.strip()

    if not isinstance(aspect_ratio, str) or aspect_ratio not in VALID_ASPECT_RATIOS:
        allowed = ", ".join(sorted(VALID_ASPECT_RATIOS))
        raise ValueError(
            f"Invalid aspect_ratio '{aspect_ratio}'. Supported values: {allowed}."
        )

    payload: dict[str, Any] = {
        "model": MODEL_ID,
        "prompt": cleaned_prompt,
        "aspect_ratio": aspect_ratio,
    }

    if image_url is not None:
        payload["image_url"] = validate_media_url(image_url, field_name="image_url")

    if last_frame_url is not None:
        payload["last_frame_url"] = validate_media_url(
            last_frame_url, field_name="last_frame_url"
        )

    if reference_images is not None:
        if isinstance(reference_images, (str, bytes)) or not isinstance(
            reference_images, Sequence
        ):
            raise ValueError("reference_images must be a sequence of image URLs.")
        if len(reference_images) > MAX_REFERENCE_IMAGES:
            raise ValueError(
                f"reference_images accepts at most {MAX_REFERENCE_IMAGES} images (got {len(reference_images)})."
            )
        validated_refs = [
            validate_media_url(ref, field_name=f"reference_images[{idx}]")
            for idx, ref in enumerate(reference_images)
        ]
        if validated_refs:
            payload["reference_images"] = validated_refs

    return payload


def detect_generation_mode(payload: dict[str, Any]) -> str:
    """Classify the generation mode represented by a validated payload."""
    if payload.get("last_frame_url"):
        return "first_last_frame"
    if payload.get("reference_images"):
        return "reference_guided"
    if payload.get("image_url"):
        return "image_to_video"
    return "text_to_video"


def estimate_batch_cost(clip_count: int) -> BatchCostEstimate:
    """Compute exact Decimal USD cost for completed clips at promo and post-promo rates."""
    if isinstance(clip_count, bool) or not isinstance(clip_count, int) or clip_count < 0:
        raise ValueError("clip_count must be a non-negative integer.")
    count = Decimal(clip_count)
    promo_total = (count * PROMO_RATE_USD).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    post_promo_total = (count * POST_PROMO_RATE_USD).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return BatchCostEstimate(
        clip_count=clip_count,
        promo_rate_usd=PROMO_RATE_USD,
        post_promo_rate_usd=POST_PROMO_RATE_USD,
        promo_total_usd=promo_total,
        post_promo_total_usd=post_promo_total,
    )


def parse_retry_after_seconds(
    header_value: str | None,
    now_utc: datetime | None = None,
) -> float:
    """Parse HTTP Retry-After header (delta-seconds or RFC 9110 HTTP-date) into seconds."""
    if header_value is None:
        return 0.0
    cleaned = header_value.strip()
    if not cleaned:
        return 0.0

    if re.fullmatch(r"\d+(?:\.\d+)?", cleaned):
        return max(0.0, float(cleaned))

    try:
        target_dt = parsedate_to_datetime(cleaned)
    except (TypeError, ValueError):
        return 0.0

    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)
    ref_now = now_utc or datetime.now(timezone.utc)
    return max(0.0, float((target_dt - ref_now).total_seconds()))


def _open_request(opener: Any, request: urllib.request.Request, timeout: float) -> Any:
    if opener is None:
        return urllib.request.urlopen(request, timeout=timeout)
    if hasattr(opener, "open"):
        return opener.open(request, timeout=timeout)
    return opener(request, timeout=timeout)


def _read_json_response(response: Any) -> tuple[int, dict[str, Any]]:
    with response:
        status = int(getattr(response, "status", 200))
        raw_bytes = response.read()
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Gateway returned invalid JSON (HTTP {status}).") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Gateway returned non-object JSON payload (HTTP {status}).")
    return status, parsed


def _extract_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read()
    except Exception:
        body = b""
    if body:
        try:
            parsed = json.loads(body.decode("utf-8"))
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    return err["message"][:240]
                if isinstance(err, str):
                    return err[:240]
                if isinstance(parsed.get("message"), str):
                    return parsed["message"][:240]
        except Exception:
            pass
    return str(exc.reason or f"HTTP {exc.code}")[:240]


def _extract_video_url(body: dict[str, Any]) -> str | None:
    """Extract and validate an HTTPS video URL from completed API429 job payloads."""
    candidate: str | None = None
    data_items = body.get("data")
    if isinstance(data_items, list) and data_items:
        first = data_items[0]
        if isinstance(first, dict) and isinstance(first.get("url"), str):
            candidate = first["url"]

    if candidate is None:
        for key in ("video_url", "url"):
            val = body.get(key)
            if isinstance(val, str):
                candidate = val
                break

    if candidate is None and isinstance(body.get("output"), dict):
        output = body["output"]
        for key in ("video_url", "url"):
            val = output.get(key)
            if isinstance(val, str):
                candidate = val
                break

    if candidate is None:
        return None
    if candidate.startswith("data:"):
        raise RuntimeError("Completed video output URL must use https://, not data:.")
    return validate_https_endpoint(candidate, field_name="video_url")


def submit_job(
    payload: dict[str, Any],
    *,
    api_key: str,
    endpoint: str = GENERATIONS_ENDPOINT,
    timeout_seconds: float = 60.0,
    idempotency_key: str | None = None,
    max_429_retries: int = 3,
    base_backoff_seconds: float = 1.0,
    max_backoff_seconds: float = 30.0,
    opener: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_utc_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Submit a validated `lancelot-video` job to POST /v1/videos/generations.

    Retries only explicit HTTP 429 rejections (honoring Retry-After or
    exponential backoff). Never blindly retries unknown transport timeouts.
    """
    validated_payload = build_generation_payload(
        prompt=payload.get("prompt", ""),
        aspect_ratio=payload.get("aspect_ratio", "9:16"),
        image_url=payload.get("image_url"),
        reference_images=payload.get("reference_images"),
        last_frame_url=payload.get("last_frame_url"),
        model=payload.get("model", MODEL_ID),
    )
    cleaned_key = _validate_api_key(api_key)
    cleaned_endpoint = validate_https_endpoint(endpoint)

    headers = {
        "Authorization": f"Bearer {cleaned_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if idempotency_key is not None:
        cleaned_idem = idempotency_key.strip()
        if not cleaned_idem or any(ch in cleaned_idem for ch in ("\r", "\n")):
            raise ValueError("idempotency_key must be a non-empty single-line string.")
        headers["Idempotency-Key"] = cleaned_idem

    body_bytes = json.dumps(validated_payload, separators=(",", ":")).encode("utf-8")

    for attempt in range(max_429_retries + 1):
        req = urllib.request.Request(
            cleaned_endpoint,
            data=body_bytes,
            headers=headers,
            method="POST",
        )
        try:
            response = _open_request(opener, req, timeout_seconds)
            http_status, data = _read_json_response(response)
        except urllib.error.HTTPError as exc:
            try:
                status_code = exc.code
                retry_header = exc.headers.get("Retry-After") if exc.headers else None
                err_detail = _extract_error_message(exc)
            finally:
                exc.close()

            if status_code == 429 and attempt < max_429_retries:
                now_utc = now_utc_fn() if now_utc_fn else datetime.now(timezone.utc)
                retry_after = parse_retry_after_seconds(retry_header, now_utc)
                backoff = min(max_backoff_seconds, base_backoff_seconds * (2**attempt))
                wait_seconds = retry_after if retry_after > 0.0 else backoff
                sleep_fn(min(max_backoff_seconds, wait_seconds))
                continue

            raise RuntimeError(
                f"Video job submission failed with HTTP {status_code}: {err_detail}"
            ) from None

        if http_status not in (200, 201, 202):
            raise RuntimeError(f"Unexpected HTTP status {http_status} from video submission.")

        raw_job_id = data.get("id") or data.get("job_id")
        job_id = validate_job_id(str(raw_job_id or ""))
        return {
            "id": job_id,
            "model": str(data.get("model") or MODEL_ID),
            "status": str(data.get("status") or "queued"),
            "http_status": http_status,
            "raw": data,
        }

    raise RuntimeError("Video job submission exhausted HTTP 429 retries.")


def poll_until_done(
    job_id: str,
    *,
    api_key: str,
    endpoint: str = GENERATIONS_ENDPOINT,
    timeout_seconds: float = 300.0,
    request_timeout_seconds: float = 30.0,
    initial_interval_seconds: float = 2.0,
    max_interval_seconds: float = 15.0,
    max_polls: int = 60,
    opener: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    now_utc_fn: Callable[[], datetime] | None = None,
) -> VideoJobResult:
    """Poll GET /v1/videos/generations/{id} until terminal completion, failure, or timeout.

    Respects HTTP 429 Retry-After headers, applies capped exponential backoff,
    and returns `ok=False, refunded=True` on terminal job failures.
    """
    cleaned_job_id = validate_job_id(job_id)
    cleaned_key = _validate_api_key(api_key)
    cleaned_endpoint = validate_https_endpoint(endpoint)

    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive.")
    if max_polls < 1:
        raise ValueError("max_polls must be at least 1.")

    poll_url = f"{cleaned_endpoint}/{urllib.parse.quote(cleaned_job_id, safe='')}"
    headers = {
        "Authorization": f"Bearer {cleaned_key}",
        "Accept": "application/json",
    }

    deadline = monotonic_fn() + timeout_seconds
    polls = 0
    retries_429 = 0

    while polls < max_polls:
        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            raise TimeoutError(
                f"Polling timed out for job '{cleaned_job_id}' after {polls} poll(s)."
            )

        polls += 1
        req = urllib.request.Request(poll_url, headers=headers, method="GET")
        req_timeout = min(request_timeout_seconds, remaining)

        try:
            response = _open_request(opener, req, req_timeout)
            http_status, data = _read_json_response(response)
        except urllib.error.HTTPError as exc:
            try:
                status_code = exc.code
                retry_header = exc.headers.get("Retry-After") if exc.headers else None
                err_detail = _extract_error_message(exc)
            finally:
                exc.close()

            if status_code in (429, 503):
                if status_code == 429:
                    retries_429 += 1
                now_utc = now_utc_fn() if now_utc_fn else datetime.now(timezone.utc)
                retry_after = parse_retry_after_seconds(retry_header, now_utc)
                backoff = min(
                    max_interval_seconds,
                    initial_interval_seconds * (2 ** max(0, retries_429 - 1)),
                )
                wait_seconds = retry_after if retry_after > 0.0 else backoff
                remaining_after = deadline - monotonic_fn()
                if remaining_after <= 0 or wait_seconds > remaining_after:
                    raise TimeoutError(
                        f"Polling deadline exceeded while waiting {wait_seconds:.2f}s after HTTP {status_code} for job '{cleaned_job_id}'."
                    ) from None
                sleep_fn(wait_seconds)
                continue

            raise RuntimeError(
                f"Polling job '{cleaned_job_id}' failed with HTTP {status_code}: {err_detail}"
            ) from None

        if http_status != 200:
            raise RuntimeError(
                f"Unexpected HTTP status {http_status} while polling job '{cleaned_job_id}'."
            )

        obj_type = str(data.get("object") or "")
        status = str(data.get("status") or ("completed" if obj_type == "video.generation" else ""))
        status_lower = status.lower()

        if obj_type == "video.generation" or status_lower in TERMINAL_SUCCESS_STATUSES:
            video_url = _extract_video_url(data)
            if not video_url:
                raise RuntimeError(
                    f"Job '{cleaned_job_id}' reported completion without a valid HTTPS video URL."
                )
            return VideoJobResult(
                job_id=cleaned_job_id,
                model=str(data.get("model") or MODEL_ID),
                status="completed",
                ok=True,
                refunded=False,
                video_url=video_url,
                polls=polls,
                retries_429=retries_429,
                error=None,
                raw=data,
            )

        if status_lower in TERMINAL_FAILURE_STATUSES:
            err_field = data.get("error")
            if isinstance(err_field, dict):
                err_msg = str(err_field.get("message") or err_field.get("code") or status_lower)
            elif isinstance(err_field, str) and err_field.strip():
                err_msg = err_field.strip()
            else:
                err_msg = f"Terminal job state: {status_lower}"
            # Failed lancelot-video jobs are automatically refunded to client balance.
            refunded_flag = bool(data.get("refunded", True))
            return VideoJobResult(
                job_id=cleaned_job_id,
                model=str(data.get("model") or MODEL_ID),
                status=status_lower,
                ok=False,
                refunded=refunded_flag,
                video_url=None,
                polls=polls,
                retries_429=retries_429,
                error=err_msg,
                raw=data,
            )

        if status_lower and status_lower not in ACTIVE_JOB_STATUSES:
            raise RuntimeError(
                f"Unknown status '{status}' returned while polling job '{cleaned_job_id}'."
            )

        remaining_after = deadline - monotonic_fn()
        delay = min(max_interval_seconds, initial_interval_seconds * (1.5 ** (polls - 1)))
        if remaining_after <= 0 or delay >= remaining_after:
            raise TimeoutError(
                f"Polling deadline reached for job '{cleaned_job_id}' (last status: '{status or 'unknown'}')."
            )
        sleep_fn(delay)

    raise TimeoutError(
        f"Polling reached max_polls={max_polls} without terminal status for job '{cleaned_job_id}'."
    )


def plan_batch(items: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Validate a batch of video job specifications and estimate promo/post-promo budget."""
    validated: list[dict[str, Any]] = []
    aspect_counts = {"16:9": 0, "9:16": 0}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"Batch item at index {idx} must be a dictionary.")
        payload = build_generation_payload(
            prompt=item.get("prompt", ""),
            aspect_ratio=item.get("aspect_ratio", "9:16"),
            image_url=item.get("image_url"),
            reference_images=item.get("reference_images"),
            last_frame_url=item.get("last_frame_url"),
            model=item.get("model", MODEL_ID),
        )
        aspect_counts[payload["aspect_ratio"]] += 1
        validated.append(payload)

    estimate = estimate_batch_cost(len(validated))
    return {
        "model": MODEL_ID,
        "endpoint": GENERATIONS_ENDPOINT,
        "clip_count": len(validated),
        "aspect_counts": aspect_counts,
        "cost_estimate": estimate.to_dict(),
        "payloads": validated,
    }


class _SyntheticResponse(io.BytesIO):
    def __init__(self, body: dict[str, Any], status: int = 200) -> None:
        super().__init__(json.dumps(body).encode("utf-8"))
        self.status = status


def run_offline_self_check() -> dict[str, Any]:
    """Run deterministic offline validation and mocked pipeline checks with 0 network calls."""
    # 1. Valid 9:16 Reels/Shorts + 16:9 YouTube/ad + multi-reference + first+last payloads
    reels_payload = build_generation_payload(
        prompt="Vertical pour-over coffee shot, warm morning steam, natural cafe sound",
        aspect_ratio="9:16",
    )
    assert reels_payload["model"] == MODEL_ID
    assert reels_payload["aspect_ratio"] == "9:16"

    yt_payload = build_generation_payload(
        prompt="Golden retriever running along a sunset beach, ocean spray, natural surf audio",
        aspect_ratio="16:9",
        image_url="https://cdn.example.invalid/frames/start.jpg",
        last_frame_url="https://cdn.example.invalid/frames/end.jpg",
    )
    assert detect_generation_mode(yt_payload) == "first_last_frame"

    ten_refs = [f"https://cdn.example.invalid/refs/ref-{i}.png" for i in range(10)]
    ref_payload = build_generation_payload(
        prompt="Consistent brand mascot unboxing sneakers in studio light",
        aspect_ratio="9:16",
        reference_images=ten_refs,
    )
    assert len(ref_payload["reference_images"]) == 10
    assert detect_generation_mode(ref_payload) == "reference_guided"

    # 2. Negative validation guards
    rejected_invalid_aspect = False
    try:
        build_generation_payload(prompt="Test clip", aspect_ratio="4:3")
    except ValueError:
        rejected_invalid_aspect = True
    assert rejected_invalid_aspect

    rejected_empty_prompt = False
    try:
        build_generation_payload(prompt="   ", aspect_ratio="16:9")
    except ValueError:
        rejected_empty_prompt = True
    assert rejected_empty_prompt

    rejected_too_many_refs = False
    try:
        build_generation_payload(
            prompt="Too many refs",
            aspect_ratio="9:16",
            reference_images=ten_refs + ["https://cdn.example.invalid/refs/ref-10.png"],
        )
    except ValueError:
        rejected_too_many_refs = True
    assert rejected_too_many_refs

    rejected_http_url = False
    try:
        build_generation_payload(
            prompt="Unsafe URL",
            aspect_ratio="16:9",
            image_url="http://insecure.example.invalid/frame.png",
        )
    except ValueError:
        rejected_http_url = True
    assert rejected_http_url

    # 3. Exact Decimal pricing for 100 clips
    cost_100 = estimate_batch_cost(100)
    assert cost_100.promo_total_usd == Decimal("1.00")
    assert cost_100.post_promo_total_usd == Decimal("2.00")

    # 4. Offline mocked submit_job + poll_until_done (429 Retry-After -> completed)
    fake_clock = [0.0]
    recorded_sleeps: list[float] = []

    def fake_monotonic() -> float:
        return fake_clock[0]

    def fake_sleep(seconds: float) -> None:
        recorded_sleeps.append(seconds)
        fake_clock[0] += seconds

    poll_step = [0]

    def fake_success_opener(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        if req.get_method() == "POST":
            return _SyntheticResponse(
                {
                    "id": "vid_selfcheck_001",
                    "object": "video.generation.job",
                    "model": MODEL_ID,
                    "status": "queued",
                },
                status=202,
            )
        poll_step[0] += 1
        if poll_step[0] == 1:
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                {"Retry-After": "3"},
                io.BytesIO(b'{"error":{"message":"Rate limited"}}'),
            )
        return _SyntheticResponse(
            {
                "id": "vid_selfcheck_001",
                "object": "video.generation",
                "model": MODEL_ID,
                "status": "completed",
                "data": [
                    {
                        "url": "https://cdn.example.invalid/videos/vid_selfcheck_001.mp4",
                        "mime_type": "video/mp4",
                    }
                ],
            },
            status=200,
        )

    submitted = submit_job(
        reels_payload,
        api_key="demo-offline-token",
        opener=fake_success_opener,
        sleep_fn=fake_sleep,
    )
    completed = poll_until_done(
        submitted["id"],
        api_key="demo-offline-token",
        opener=fake_success_opener,
        sleep_fn=fake_sleep,
        monotonic_fn=fake_monotonic,
    )
    assert completed.ok is True
    assert completed.refunded is False
    assert completed.retries_429 == 1
    assert recorded_sleeps == [3.0]

    # 5. Offline mocked terminal failure -> refunded=True
    def fake_failed_opener(req: urllib.request.Request, timeout: float = 30.0) -> Any:
        return _SyntheticResponse(
            {
                "id": "vid_selfcheck_fail",
                "object": "video.generation.job",
                "model": MODEL_ID,
                "status": "failed",
                "error": {"message": "Synthetic generation error"},
            },
            status=200,
        )

    failed = poll_until_done(
        "vid_selfcheck_fail",
        api_key="demo-offline-token",
        opener=fake_failed_opener,
        sleep_fn=fake_sleep,
        monotonic_fn=fake_monotonic,
    )
    assert failed.ok is False
    assert failed.status == "failed"
    assert failed.refunded is True

    return {
        "ok": True,
        "model": MODEL_ID,
        "endpoint": GENERATIONS_ENDPOINT,
        "promo_rate_usd": str(PROMO_RATE_USD),
        "post_promo_rate_usd": str(POST_PROMO_RATE_USD),
        "promo_100_clips_usd": str(cost_100.promo_total_usd),
        "post_promo_100_clips_usd": str(cost_100.post_promo_total_usd),
        "supported_aspects": sorted(VALID_ASPECT_RATIOS),
        "max_reference_images": MAX_REFERENCE_IMAGES,
        "validation_checks_passed": (
            rejected_invalid_aspect
            and rejected_empty_prompt
            and rejected_too_many_refs
            and rejected_http_url
        ),
        "offline_poll_429_verified": completed.ok and completed.retries_429 == 1,
        "offline_failed_refund_verified": (not failed.ok) and failed.refunded,
        "network_calls": 0,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "API429 Lancelot Video (lancelot-video) pipeline CLI. "
            "Run with no arguments or --self-check for an offline self-check."
        )
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Run deterministic offline self-checks with 0 network calls and print JSON.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate payload and estimate cost without sending any HTTP requests.",
    )
    parser.add_argument(
        "--prompt",
        type=str,
        default=None,
        help="Text prompt describing the 10-second 720p video clip.",
    )
    parser.add_argument(
        "--aspect",
        "--aspect-ratio",
        dest="aspect_ratio",
        type=str,
        default="9:16",
        help="Output aspect ratio: 9:16 (Reels/Shorts) or 16:9 (YouTube/ads).",
    )
    parser.add_argument(
        "--image-url",
        type=str,
        default=None,
        help="Optional HTTPS or data:image/...;base64,... start frame URL.",
    )
    parser.add_argument(
        "--last-frame-url",
        type=str,
        default=None,
        help="Optional HTTPS or data:image/...;base64,... end frame URL for transitions.",
    )
    parser.add_argument(
        "--ref",
        "--reference-image",
        dest="reference_images",
        action="append",
        default=None,
        help="Optional reference image URL (repeatable up to 10 times).",
    )
    parser.add_argument(
        "--clips",
        type=int,
        default=1,
        help="Clip count for --dry-run budget estimation (default: 1).",
    )
    parser.add_argument(
        "--endpoint",
        type=str,
        default=GENERATIONS_ENDPOINT,
        help=f"Override generations endpoint (default: {GENERATIONS_ENDPOINT}).",
    )
    parser.add_argument(
        "--idempotency-key",
        type=str,
        default=None,
        help="Optional Idempotency-Key header for live POST submissions.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Maximum polling timeout in seconds for live runs (default: 300).",
    )
    parser.add_argument(
        "--no-poll",
        action="store_true",
        help="Submit the job and print its job_id without waiting for completion.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = _build_arg_parser()

    if not raw_argv:
        summary = run_offline_self_check()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    args = parser.parse_args(raw_argv)

    if args.self_check:
        summary = run_offline_self_check()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    if not args.prompt:
        parser.error("--prompt is required unless running --self-check or no arguments.")

    try:
        payload = build_generation_payload(
            prompt=args.prompt,
            aspect_ratio=args.aspect_ratio,
            image_url=args.image_url,
            reference_images=args.reference_images,
            last_frame_url=args.last_frame_url,
        )
        estimate = estimate_batch_cost(args.clips)
        endpoint = validate_https_endpoint(args.endpoint)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 2

    if args.dry_run:
        output = {
            "ok": True,
            "dry_run": True,
            "model": MODEL_ID,
            "mode": detect_generation_mode(payload),
            "endpoint": endpoint,
            "payload": payload,
            "cost_estimate": estimate.to_dict(),
            "network_calls": 0,
        }
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0

    api_key = os.environ.get("API429_API_KEY", "").strip()
    if not api_key:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "Set API429_API_KEY in the environment before running a live generation, or pass --dry-run.",
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2

    try:
        submitted = submit_job(
            payload,
            api_key=api_key,
            endpoint=endpoint,
            idempotency_key=args.idempotency_key,
        )
        if args.no_poll:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "job_id": submitted["id"],
                        "model": submitted["model"],
                        "status": submitted["status"],
                        "poll_url": f"{endpoint}/{urllib.parse.quote(submitted['id'], safe='')}",
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        result = poll_until_done(
            submitted["id"],
            api_key=api_key,
            endpoint=endpoint,
            timeout_seconds=args.timeout,
        )
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
        return 0 if result.ok else 1
    except (RuntimeError, TimeoutError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
