"""Supadata transcript client.

Native captions stay on the existing `/v1/youtube/transcript` path.
When those are missing, this client calls `/v1/transcript?mode=auto` so
Supadata can fall back to Whisper on their side — Lightsail never downloads
YouTube audio.

API keys are read from the environment (never hardcoded). A key that returns
HTTP 429 with error=limit-exceeded is skipped for the rest of this process.
Job polling always uses the key that created the job.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # tests / slim environments
    def load_dotenv(*_args, **_kwargs):
        return False

from app.services.transcript.text_utils import ms_to_hhmmss

try:
    from app.utils.logger import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)


_RETRY_WITH_NEXT_KEY = object()
_REASON_MAX = 200

_process_pool: Optional["SupadataKeyPool"] = None
_process_pool_lock = threading.Lock()


def load_supadata_keys() -> list[str]:
    """SUPERDATA_KEY (or superdata_KEY) first, then new keys from SUPERDATA_KEYS.

    SUPERDATA_KEYS is comma-separated. Empty segments are dropped, surrounding
    whitespace is stripped, and duplicates keep the earliest position.
    """
    primary = (os.getenv("SUPERDATA_KEY") or os.getenv("superdata_KEY") or "").strip()
    extras_raw = os.getenv("SUPERDATA_KEYS") or ""
    ordered: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        key = value.strip()
        if not key or key in seen:
            return
        seen.add(key)
        ordered.append(key)

    if primary:
        add(primary)
    for part in extras_raw.split(","):
        add(part)
    return ordered


def get_process_pool() -> "SupadataKeyPool":
    """Singleton pool so native captions and Whisper share exhausted keys."""
    global _process_pool
    if _process_pool is not None:
        return _process_pool
    with _process_pool_lock:
        if _process_pool is None:
            load_dotenv()
            _process_pool = SupadataKeyPool(load_supadata_keys())
        return _process_pool


def _json_object(response: requests.Response) -> Optional[dict[str, Any]]:
    try:
        body = response.json()
    except Exception:
        return None
    if isinstance(body, dict):
        return body
    return None


def _is_limit_exceeded(response: requests.Response) -> bool:
    if response.status_code != 429:
        return False
    body = _json_object(response)
    return body is not None and body.get("error") == "limit-exceeded"


def _is_rate_limit(response: requests.Response) -> bool:
    """Free-plan 1 request/second. Retry the same key; do not burn the quota rotation."""
    if not _is_limit_exceeded(response):
        return False
    return "rate" in _limit_reason(response).lower()


def _is_plan_limit(response: requests.Response) -> bool:
    """Monthly credit quota. This key is done until the process restarts."""
    return _is_limit_exceeded(response) and not _is_rate_limit(response)


def _limit_reason(response: requests.Response) -> str:
    body = _json_object(response)
    raw = "limit-exceeded"
    if body is not None:
        details = body.get("details") or body.get("message") or raw
        raw = str(details)
    cleaned = " ".join(raw.split())
    return cleaned[:_REASON_MAX] or "limit-exceeded"


def _headers(api_key: str) -> dict[str, str]:
    return {"x-api-key": api_key}


@dataclass
class _Attempt:
    response: Optional[requests.Response]
    key_index: Optional[int]


class SupadataKeyPool:
    """Ordered Supadata keys. Exhausted indexes stay skipped until process restart."""

    def __init__(self, keys: list[str]) -> None:
        self._keys = list(keys)
        self._exhausted: set[int] = set()
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        with self._lock:
            exhausted = sorted(offset + 1 for offset in self._exhausted)
        return f"SupadataKeyPool(count={len(self._keys)}, exhausted={exhausted})"

    @property
    def configured_count(self) -> int:
        return len(self._keys)

    def first_available(self) -> Optional[tuple[int, str]]:
        with self._lock:
            for offset, key in enumerate(self._keys):
                if offset not in self._exhausted:
                    return offset + 1, key
        return None

    def _first_index(self) -> Optional[int]:
        found = self.first_available()
        if found is None:
            return None
        return found[0]

    def _mark_exhausted(self, index: int) -> None:
        with self._lock:
            offset = index - 1
            if 0 <= offset < len(self._keys):
                self._exhausted.add(offset)

    def _key_at(self, index: int) -> Optional[str]:
        with self._lock:
            offset = index - 1
            if 0 <= offset < len(self._keys):
                return self._keys[offset]
        return None

    def note_exhausted(self, index: int, reason: str, *, during_poll: bool = False) -> None:
        """Remember a limit-exceeded key and log only its index plus the reason."""
        self._mark_exhausted(index)
        nxt = self._first_index()
        where = " during poll" if during_poll else ""
        if nxt is None:
            logger.warning(
                f"[YT Supadata] key #{index} exhausted{where}: {reason}. No keys left"
            )
            return
        if during_poll:
            logger.warning(
                f"[YT Supadata] key #{index} exhausted during poll: {reason}. "
                f"Abandoning job and retrying with key #{nxt}"
            )
            return
        logger.warning(
            f"[YT Supadata] key #{index} exhausted: {reason}. Switching to key #{nxt}"
        )

    def request(
        self,
        url: str,
        *,
        params: Optional[dict[str, str]] = None,
        timeout: int,
        key_index: Optional[int] = None,
    ) -> _Attempt:
        """GET url.

        key_index pins the key that created a job (no rotation).
        Otherwise retry the same request on the next key only for HTTP 429
        limit-exceeded. Other HTTP statuses and network errors are returned
        or raised as-is.
        """
        if key_index is not None:
            api_key = self._key_at(key_index)
            if not api_key:
                return _Attempt(None, None)
            response = requests.get(
                url,
                headers=_headers(api_key),
                params=params,
                timeout=timeout,
            )
            return _Attempt(response, key_index)

        attempted = False
        rate_retries = 0
        rate_limit_retries = int(os.getenv("SUPADATA_RATE_LIMIT_RETRIES", "6"))
        rate_limit_sleep = float(os.getenv("SUPADATA_RATE_LIMIT_SLEEP", "3"))
        while True:
            picked = self.first_available()
            if picked is None:
                if self._keys and not attempted:
                    logger.warning("[YT Supadata] all keys exhausted")
                return _Attempt(None, None)
            index, api_key = picked
            attempted = True
            response = requests.get(
                url,
                headers=_headers(api_key),
                params=params,
                timeout=timeout,
            )
            if _is_rate_limit(response):
                rate_retries += 1
                if rate_retries > rate_limit_retries:
                    logger.warning(
                        f"[YT Supadata] key #{index} still rate-limited after {rate_limit_retries} waits"
                    )
                    return _Attempt(response, index)
                logger.warning(
                    f"[YT Supadata] key #{index} rate-limited. Waiting {rate_limit_sleep:.0f}s on the same key"
                )
                time.sleep(rate_limit_sleep)
                continue
            if _is_plan_limit(response):
                self.note_exhausted(index, _limit_reason(response))
                continue
            return _Attempt(response, index)


class SupadataTranscriptClient:
    """GET /v1/transcript with job polling for long Whisper jobs."""

    BASE_URL = "https://api.supadata.ai/v1"

    def __init__(self, pool: Optional[SupadataKeyPool] = None) -> None:
        load_dotenv()
        self.poll_interval = int(os.getenv("SUPADATA_POLL_INTERVAL", "2"))
        self.poll_timeout = int(os.getenv("SUPADATA_POLL_TIMEOUT", "1800"))
        self.request_timeout = int(os.getenv("SUPADATA_GENERATE_TIMEOUT", "150"))
        self._pool = pool if pool is not None else get_process_pool()

    @property
    def api_key(self) -> Optional[str]:
        found = self._pool.first_available()
        if found is None:
            return None
        return found[1]

    @api_key.setter
    def api_key(self, value: Optional[str]) -> None:
        # Single-key override used by existing tests. Production uses the process pool.
        text = (value or "").strip()
        self._pool = SupadataKeyPool([text] if text else [])

    @staticmethod
    def to_bracketed_transcript(content: Any) -> str:
        if isinstance(content, str):
            text = content.strip()
            return f"[00:00:00] {text}" if text else ""
        if not isinstance(content, list):
            return ""
        lines: list[str] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            text = strip_text(item.get("text"))
            if not text:
                continue
            ts = ms_to_hhmmss(item.get("offset") or 0)
            lines.append(f"[{ts}] {text}")
        return "\n".join(lines)

    def transcribe(self, video_url: str, mode: str = "auto") -> Optional[str]:
        if not video_url:
            return None
        if self._pool.configured_count == 0:
            logger.warning(
                "[YT Supadata] SUPERDATA_KEY/SUPERDATA_KEYS missing; skip Whisper fallback"
            )
            return None

        logger.info(f"[YT Supadata] mode={mode} url={video_url}")
        for _ in range(self._pool.configured_count):
            attempt = self._pool.request(
                f"{self.BASE_URL}/transcript",
                params={"url": video_url, "mode": mode, "text": "false"},
                timeout=self.request_timeout,
            )
            if attempt.response is None:
                return None
            outcome = self._finish_attempt(attempt)
            if outcome is _RETRY_WITH_NEXT_KEY:
                continue
            return outcome
        return None

    def _finish_attempt(self, attempt: _Attempt) -> Any:
        response = attempt.response
        key_index = attempt.key_index
        if response is None or key_index is None:
            return None
        if response.status_code == 202:
            job_id = (response.json() or {}).get("jobId")
            if not job_id:
                logger.warning("[YT Supadata] 202 without jobId")
                return None
            logger.info(f"[YT Supadata] async job_id={job_id} key=#{key_index}")
            return self._poll_or_retry(str(job_id), key_index)
        if response.status_code != 200:
            logger.warning(
                f"[YT Supadata] request failed: {response.status_code} - {response.text[:500]}"
            )
            return None

        data = response.json() or {}
        if data.get("jobId") and not data.get("content"):
            logger.info(f"[YT Supadata] async job_id={data.get('jobId')} key=#{key_index}")
            return self._poll_or_retry(str(data["jobId"]), key_index)
        return self._content_or_none(data.get("content"))

    def _poll_or_retry(self, job_id: str, key_index: int) -> Any:
        polled = self._poll_job(job_id, key_index)
        if polled is _RETRY_WITH_NEXT_KEY:
            return _RETRY_WITH_NEXT_KEY
        return polled

    def _poll_job(self, job_id: str, key_index: int) -> Any:
        started = time.time()
        self._plan_poll_seen = 0
        while True:
            attempt = self._pool.request(
                f"{self.BASE_URL}/transcript/{job_id}",
                timeout=30,
                key_index=key_index,
            )
            response = attempt.response
            if response is None:
                logger.warning(f"[YT Supadata] poll skipped; key #{key_index} unavailable")
                return None
            if _is_rate_limit(response):
                wait = max(self.poll_interval, float(os.getenv("SUPADATA_RATE_LIMIT_SLEEP", "3")))
                logger.warning(
                    f"[YT Supadata] key #{key_index} rate-limited during poll. Waiting {wait:.0f}s"
                )
                time.sleep(wait)
                continue
            if _is_plan_limit(response):
                # The job is already billed to this key. Opening another key
                # starts a second full-price job. Stay on this job briefly,
                # then stop without rotating.
                retries = getattr(self, "_plan_poll_retries", None)
                if retries is None:
                    retries = int(os.getenv("SUPADATA_PLAN_POLL_RETRIES", "4"))
                seen = getattr(self, "_plan_poll_seen", 0) + 1
                self._plan_poll_seen = seen
                if seen <= retries:
                    wait = max(self.poll_interval, float(os.getenv("SUPADATA_RATE_LIMIT_SLEEP", "3")))
                    logger.warning(
                        f"[YT Supadata] key #{key_index} over plan during poll. "
                        f"Waiting {wait:.0f}s on the same job"
                    )
                    time.sleep(wait)
                    continue
                self._pool._mark_exhausted(key_index)
                logger.warning(
                    f"[YT Supadata] key #{key_index} still over plan: {_limit_reason(response)}. "
                    "Not starting another transcript job"
                )
                return None
            if response.status_code != 200:
                logger.warning(
                    f"[YT Supadata] poll failed: {response.status_code} - {response.text[:500]}"
                )
                return None
            data = response.json() or {}
            status = data.get("status")
            if status == "completed":
                logger.info("[YT Supadata] job completed")
                return self._content_or_none(data.get("content"))
            if status == "failed":
                logger.warning(f"[YT Supadata] job failed: {data.get('error')}")
                return None
            if time.time() - started > self.poll_timeout:
                logger.warning("[YT Supadata] poll timeout")
                return None
            logger.info(f"[YT Supadata] job status={status}")
            time.sleep(self.poll_interval)

    def _content_or_none(self, content: Any) -> Optional[str]:
        transcript = self.to_bracketed_transcript(content)
        if not transcript.strip():
            logger.warning("[YT Supadata] empty transcript")
            return None
        logger.info(f"[YT Supadata] transcript length={len(transcript)}")
        return transcript


def strip_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()
