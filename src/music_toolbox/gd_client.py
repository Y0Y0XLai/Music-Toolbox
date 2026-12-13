"""GD Studio public API client with rate limiting, TTL caching, and cover upgrading."""

from __future__ import annotations

import hashlib
import json
import random
import re
import ssl
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from dataclasses import replace
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence
from urllib.parse import urlparse

if TYPE_CHECKING:
    import httpx

from .audio_probe import probe_remote_audio
from .formatting import format_bytes
from .gd_import import extract_netease_playlist_id
from .image_ops import validate_and_probe_image
from .io_utils import atomic_write_json
from .matcher import normalize_compact, score_gd_candidate
from .models import (
    GD_SOURCE_CATALOG,
    GD_VALID_BRS,
    CoverArt,
    DownloadCancelledError,
    GDTrack,
    gd_source_label,
    normalize_gd_source_id,
)

_HTTPX_LOCK = threading.Lock()
httpx: Any = None


def _ensure_httpx() -> Any:
    """Import httpx lazily so GUI startup stays fast; warmed post-show on a background thread."""
    global httpx
    if httpx is None:
        with _HTTPX_LOCK:
            if httpx is None:
                import httpx as _httpx

                httpx = _httpx
    return httpx


GD_API_URL = "https://music-api.gdstudio.xyz/api.php"
_DEAD_URL_STATUS_CODES = (401, 403, 404, 410)
_RETRYABLE_STATUS_CODES = (429, 502, 503, 504)
_HOST_COOLDOWN_SEC = 20.0
_SOURCE_COOLDOWN_SEC = 45.0


class GDServiceUnavailableError(RuntimeError):
    """Human-readable error raised when GD API or an upstream source is temporarily unavailable."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        source: str = "",
        reason: str = "",
        host_wide: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.source = source
        self.reason = reason or message
        self.host_wide = host_wide


def format_gd_error_message(
    exc: Exception,
    *,
    status_code: int | None = None,
) -> tuple[str, str, int | None, bool]:
    """Translate raw httpx/JSON failures into ``(user_message, short_reason, status_code, is_host_wide)``."""
    _ensure_httpx()
    if isinstance(exc, GDServiceUnavailableError):
        return str(exc), exc.reason, exc.status_code, exc.host_wide
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 429:
            return "GD API 請求次數達上限（1 分鐘最多 10 次），請稍後再試", "HTTP 429 請求受限", code, True
        if code == 503:
            return "GD API 伺服器繁忙（HTTP 503），請稍後再試", "HTTP 503 伺服器繁忙", code, True
        if code in (502, 504):
            return f"GD API 暫時無法連線（HTTP {code}），伺服器可能正在維護或過載", f"HTTP {code} 暫時維護", code, True
        if code >= 500:
            return f"GD API 伺服器錯誤（HTTP {code}），請稍後再試", f"HTTP {code} 伺服器錯誤", code, True
        if code in (401, 403):
            return f"GD API 拒絕存取（HTTP {code}）", f"HTTP {code} 拒絕存取", code, True
        if code == 400:
            detail = ""
            try:
                payload = exc.response.json()
                if isinstance(payload, dict):
                    detail = str(payload.get("detail") or "").strip()
            except Exception:
                detail = ""
            if "source" in detail.lower() and "not supported" in detail.lower():
                return "此音源或模式目前未開放（GD API HTTP 400）", "音源未開放", code, False
            if detail:
                return f"GD API 請求參數不支援：{detail}", "HTTP 400", code, False
        return f"GD API 回應異常（HTTP {code}）", f"HTTP {code}", code, False
    if isinstance(exc, httpx.TimeoutException):
        return "GD API 連線逾時，請稍後再試", "連線逾時", status_code, False
    if isinstance(exc, httpx.TransportError):
        return "無法連線至 GD API，請檢查網路或代理設定", "無法連線", status_code, True
    if isinstance(exc, ValueError):
        return "GD API 回應格式異常，伺服器可能正在維護中", "回應格式異常", status_code, True
    return str(exc) or "GD API 請求失敗", "請求失敗", status_code, False
_QOBUZ_SIZE_RE = re.compile(r"_(?:230|300|600|max)\.jpg$", re.IGNORECASE)
_APPLE_SIZE_RE = re.compile(r"/\d+x\d+bb\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)
_TIDAL_SIZE_RE = re.compile(r"/\d+x\d+\.jpg$", re.IGNORECASE)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_CONTENT_RANGE_UNSAT_RE = re.compile(r"^bytes\s+\*/(\d+)$", re.IGNORECASE)
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class RateLimiter:
    """Observable, host-bucketed dual-window limiter (default 10s burst + 60s main window) with persistence."""

    def __init__(
        self,
        min_interval_sec: float = 1.2,
        max_per_window: int = 9,
        window_sec: float = 60.0,
        *,
        burst_max: int | None = None,
        burst_window_sec: float = 10.0,
        state_path: Path | None = None,
    ) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.max_per_window = max(1, int(max_per_window))
        self.window_sec = max(1.0, float(window_sec))
        if burst_max is None and self.max_per_window == 9 and self.window_sec == 60.0:
            self.burst_max: int | None = 4
        else:
            self.burst_max = max(1, int(burst_max)) if burst_max is not None else None
        self.burst_window_sec = max(0.5, float(burst_window_sec))
        self._state_path = state_path
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {"default": deque()}
        self._last_request_by_bucket: dict[str, float] = {}
        self._cooldown_until_by_bucket: dict[str, float] = {}
        self._listeners: list[Callable[[int, int, float], None]] = []
        self._persist_lock = threading.Lock()
        self._persist_seq = 0
        self._persisted_seq = 0
        if self._state_path is not None:
            self._load_state()

    def add_listener(self, callback: Callable[[int, int, float], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[int, int, float], None]) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _prune_locked(self, bucket: str, now_epoch: float) -> deque[float]:
        q = self._buckets.setdefault(bucket, deque())
        cutoff = now_epoch - self.window_sec
        while q and q[0] <= cutoff:
            q.popleft()
        return q

    def _burst_wait_locked(
        self,
        q: deque[float],
        now_epoch: float,
        *,
        reserve_slots: int = 0,
    ) -> float:
        if self.burst_max is None or not q:
            return 0.0
        reserve = max(0, int(reserve_slots))
        eff_burst = max(1, self.burst_max - min(1, reserve)) if reserve > 0 else self.burst_max
        cutoff = now_epoch - self.burst_window_sec
        recent = [ts for ts in q if ts > cutoff]
        if len(recent) >= eff_burst:
            idx = len(recent) - eff_burst
            return max(0.0, recent[idx] + self.burst_window_sec - now_epoch)
        return 0.0

    def _status_locked(self, bucket: str, now_epoch: float) -> tuple[int, int, float]:
        q = self._prune_locked(bucket, now_epoch)
        cooldown = max(0.0, self._cooldown_until_by_bucket.get(bucket, 0.0) - now_epoch)
        if len(q) >= self.max_per_window:
            window_cd = max(0.0, q[0] + self.window_sec - now_epoch)
            cooldown = max(cooldown, window_cd)
        burst_cd = self._burst_wait_locked(q, now_epoch)
        if burst_cd > 0.0:
            cooldown = max(cooldown, burst_cd)
        return len(q), self.max_per_window, round(cooldown, 2)

    def _notify_listeners(self, status: tuple[int, int, float]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(status[0], status[1], status[2])
            except Exception:
                pass

    def _load_state(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        now_epoch = time.time()
        cutoff = now_epoch - self.window_sec
        buckets_raw = raw.get("buckets")
        if isinstance(buckets_raw, dict):
            for bname, ts_list in buckets_raw.items():
                if not isinstance(bname, str) or not isinstance(ts_list, list):
                    continue
                valid_ts = sorted(
                    float(t)
                    for t in ts_list
                    if isinstance(t, (int, float)) and cutoff < float(t) <= now_epoch + 5.0
                )
                self._buckets[bname] = deque(valid_ts[-self.max_per_window :])

    def _build_state_payload_locked(self) -> tuple[int, dict[str, Any]] | None:
        if self._state_path is None:
            return None
        self._persist_seq += 1
        return (
            self._persist_seq,
            {
                "schema_version": 1,
                "buckets": {b: list(q) for b, q in self._buckets.items() if q},
            },
        )

    def _flush_state_payload(self, seq: int, payload: dict[str, Any]) -> None:
        if self._state_path is None:
            return
        with self._persist_lock:
            if seq <= self._persisted_seq:
                return
            try:
                atomic_write_json(self._state_path, payload, prefix=".mtb_rl_", fsync=False)
                self._persisted_seq = seq
            except Exception:
                pass

    def get_status(self, bucket: str = "default") -> tuple[int, int, float]:
        """Return ``(used, limit, cooldown_sec)`` for the given host/source bucket."""
        with self._lock:
            return self._status_locked(bucket, time.time())

    def has_headroom(self, bucket: str = "default", *, reserve_slots: int = 0) -> bool:
        """Return True when a request with ``reserve_slots`` can proceed without waiting on window/burst/cooldown."""
        with self._lock:
            now_epoch = time.time()
            q = self._prune_locked(bucket, now_epoch)
            if self._cooldown_until_by_bucket.get(bucket, 0.0) > now_epoch:
                return False
            reserve = max(0, int(reserve_slots))
            eff_max = max(1, self.max_per_window - reserve) if reserve > 0 else self.max_per_window
            if len(q) >= eff_max:
                return False
            return self._burst_wait_locked(q, now_epoch, reserve_slots=reserve) <= 0.0

    def next_release_sec(self, bucket: str = "default") -> float:
        """Return seconds until the oldest in-window request, burst limit, or server cooldown expires (0.0 if idle)."""
        with self._lock:
            now_epoch = time.time()
            q = self._prune_locked(bucket, now_epoch)
            waits: list[float] = []
            if q:
                waits.append(max(0.0, q[0] + self.window_sec - now_epoch))
            burst_cd = self._burst_wait_locked(q, now_epoch)
            if burst_cd > 0.0:
                waits.append(burst_cd)
            cd = max(0.0, self._cooldown_until_by_bucket.get(bucket, 0.0) - now_epoch)
            if cd > 0.0:
                waits.append(cd)
            if not waits:
                return 0.0
            return max(0.01, round(min(waits), 2))

    def record_server_cooldown(self, seconds: float, *, bucket: str = "default") -> None:
        """Record a server-mandated cooldown (e.g. HTTP 429 Retry-After) and notify observers."""
        with self._lock:
            now_epoch = time.time()
            until = now_epoch + max(0.0, float(seconds))
            if until > self._cooldown_until_by_bucket.get(bucket, 0.0):
                self._cooldown_until_by_bucket[bucket] = until
            status = self._status_locked(bucket, now_epoch)
        self._notify_listeners(status)

    def clear_server_cooldown(self, *, bucket: str = "default") -> None:
        """Clear an elapsed server cooldown and notify observers."""
        with self._lock:
            self._cooldown_until_by_bucket.pop(bucket, None)
            status = self._status_locked(bucket, time.time())
        self._notify_listeners(status)

    @staticmethod
    def _sleep_cancellable(
        duration: float,
        cancel_event: threading.Event | None,
    ) -> None:
        deadline = time.monotonic() + max(0.0, duration)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.2))

    def acquire(
        self,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        bucket: str = "default",
        reserve_slots: int = 0,
    ) -> None:
        """Block until spacing, cooldown, burst, and window limits allow a request (respecting optional reserve)."""
        last_notified = 0.0
        reserve = max(0, int(reserve_slots))
        eff_max = max(1, self.max_per_window - reserve) if reserve > 0 else self.max_per_window
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            wait_for = 0.0
            window_wait = 0.0
            status_to_emit: tuple[int, int, float] | None = None
            with self._lock:
                now_epoch = time.time()
                now_mono = time.monotonic()
                q = self._prune_locked(bucket, now_epoch)

                srv_cd = self._cooldown_until_by_bucket.get(bucket, 0.0) - now_epoch
                if srv_cd > 0:
                    window_wait = max(window_wait, srv_cd)
                    wait_for = max(wait_for, srv_cd)

                if len(q) >= eff_max:
                    idx = len(q) - eff_max
                    win_cd = q[idx] + self.window_sec - now_epoch + 0.05
                    window_wait = max(window_wait, win_cd)
                    wait_for = max(wait_for, win_cd)

                burst_cd = self._burst_wait_locked(q, now_epoch, reserve_slots=reserve)
                if burst_cd > 0.0:
                    b_wait = burst_cd + 0.05
                    window_wait = max(window_wait, b_wait)
                    wait_for = max(wait_for, b_wait)

                last_req = self._last_request_by_bucket.get(bucket, 0.0)
                since_last = now_mono - last_req
                if last_req > 0 and since_last < self.min_interval_sec:
                    wait_for = max(wait_for, self.min_interval_sec - since_last)

                persist_snap: tuple[int, dict[str, Any]] | None = None
                if wait_for <= 0:
                    self._last_request_by_bucket[bucket] = now_mono
                    q.append(now_epoch)
                    persist_snap = self._build_state_payload_locked()
                    status_to_emit = self._status_locked(bucket, now_epoch)
                elif reserve == 0:
                    status_to_emit = self._status_locked(bucket, now_epoch)

            if persist_snap is not None:
                self._flush_state_payload(persist_snap[0], persist_snap[1])
            if status_to_emit is not None:
                self._notify_listeners(status_to_emit)
            if wait_for <= 0:
                return

            if wait_cb is not None and window_wait > 2.0:
                now_m = time.monotonic()
                if now_m - last_notified >= 1.0:
                    last_notified = now_m
                    wait_cb(wait_for)

            self._sleep_cancellable(min(wait_for, 1.0), cancel_event)


_SSL_CTX_LOCK = threading.Lock()
_SHARED_SSL_CTX: ssl.SSLContext | None = None


def _get_shared_ssl_context() -> ssl.SSLContext:
    """Create and cache one shared certifi-backed SSLContext so multiple httpx clients verify reliably without reloading CAs."""
    global _SHARED_SSL_CTX
    if _SHARED_SSL_CTX is None:
        with _SSL_CTX_LOCK:
            if _SHARED_SSL_CTX is None:
                import certifi

                _SHARED_SSL_CTX = ssl.create_default_context(cafile=certifi.where())
    return _SHARED_SSL_CTX


class GDClient:
    """Client for GD Studio's official public music API (default joox & netease, plus custom sources)."""

    API_BUCKET: str = urlparse(GD_API_URL).netloc or "default"
    SUPPORTED_SOURCES = ("joox", "netease")
    KNOWN_SOURCES = tuple(sid for sid, _, _ in GD_SOURCE_CATALOG)

    def __init__(
        self,
        min_interval_sec: float = 1.2,
        cache_ttl_sec: float = 900.0,
        url_cache_ttl_sec: float = 900.0,
        api_client: httpx.Client | None = None,
        cdn_client: httpx.Client | None = None,
        max_cache_entries: int = 256,
        max_cover_entries: int = 24,
        rate_limit_state_path: Path | None = None,
    ) -> None:
        self.rate_limiter = RateLimiter(
            min_interval_sec=min_interval_sec,
            max_per_window=9,
            window_sec=60.0,
            burst_max=4,
            burst_window_sec=10.0,
            state_path=rate_limit_state_path,
        )
        self.cache_ttl_sec = cache_ttl_sec
        self.url_cache_ttl_sec = min(float(cache_ttl_sec), max(1.0, float(url_cache_ttl_sec)))
        self._max_cache_entries = max(16, int(max_cache_entries))
        self._max_cover_entries = max(4, int(max_cover_entries))
        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[tuple[Any, ...], tuple[float, Any]] = OrderedDict()
        self._cover_cache: OrderedDict[tuple[Any, ...], tuple[float, CoverArt]] = OrderedDict()
        self._health_lock = threading.Lock()
        self._service_state = "ok"
        self._service_reason = ""
        self._consecutive_host_failures = 0
        self._host_cooldown_until = 0.0
        self._source_failures: dict[str, tuple[int, float]] = {}
        self._health_listeners: list[Callable[[str, str], None]] = []
        self.last_partial_failures: list[tuple[str, str]] = []
        self._owns_api = api_client is None
        self._owns_cdn = cdn_client is None
        self._http_lock = threading.Lock()
        self._tls = threading.local()
        self._pool_limits: Any = None
        self._api_client: httpx.Client | None = api_client
        self._cdn_client: httpx.Client | None = cdn_client

    def last_probe_had_transient_error(self) -> bool:
        """Return True when the most recent `probe_track_audio` call on this thread hit a transient API/CDN error."""
        return bool(getattr(self._tls, "last_probe_transient_error", False))

    def _get_pool_limits(self) -> Any:
        if self._pool_limits is None:
            hx = _ensure_httpx()
            self._pool_limits = hx.Limits(
                max_connections=20,
                max_keepalive_connections=10,
                keepalive_expiry=60.0,
            )
        return self._pool_limits

    @property
    def api_client(self) -> httpx.Client:
        if self._api_client is None:
            with self._http_lock:
                if self._api_client is None:
                    hx = _ensure_httpx()
                    self._api_client = hx.Client(
                        timeout=hx.Timeout(20.0, connect=10.0),
                        headers={"User-Agent": DEFAULT_UA},
                        follow_redirects=True,
                        limits=self._get_pool_limits(),
                        verify=_get_shared_ssl_context(),
                        http2=True,
                    )
        return self._api_client

    @api_client.setter
    def api_client(self, value: httpx.Client) -> None:
        self._api_client = value

    @property
    def cdn_client(self) -> httpx.Client:
        if self._cdn_client is None:
            with self._http_lock:
                if self._cdn_client is None:
                    hx = _ensure_httpx()
                    self._cdn_client = hx.Client(
                        timeout=hx.Timeout(30.0, connect=10.0),
                        headers={"User-Agent": DEFAULT_UA},
                        follow_redirects=True,
                        limits=self._get_pool_limits(),
                        verify=_get_shared_ssl_context(),
                        http2=True,
                    )
        return self._cdn_client

    @cdn_client.setter
    def cdn_client(self, value: httpx.Client) -> None:
        self._cdn_client = value

    def set_min_interval(self, min_interval_sec: float) -> None:
        self.rate_limiter.min_interval_sec = max(0.0, float(min_interval_sec))

    def close(self) -> None:
        if self._owns_api and self._api_client is not None:
            self._api_client.close()
        if self._owns_cdn and self._cdn_client is not None:
            self._cdn_client.close()

    def get_quota_status(self) -> tuple[int, int, float]:
        """Return ``(used, limit, cooldown_sec)`` for the active GD API rate-limit bucket."""
        return self.rate_limiter.get_status(bucket=self.API_BUCKET)

    def get_quota_next_release_sec(self) -> float:
        """Return seconds until the oldest GD API request in the sliding window expires."""
        return self.rate_limiter.next_release_sec(bucket=self.API_BUCKET)

    def add_health_listener(self, callback: Callable[[str, str], None]) -> None:
        with self._health_lock:
            if callback not in self._health_listeners:
                self._health_listeners.append(callback)

    def remove_health_listener(self, callback: Callable[[str, str], None]) -> None:
        with self._health_lock:
            if callback in self._health_listeners:
                self._health_listeners.remove(callback)

    def get_service_health(self) -> tuple[str, str]:
        """Return ``(state, reason)`` where state is ``'ok'``, ``'degraded'``, or ``'offline'``."""
        with self._health_lock:
            return self._service_state, self._service_reason

    def _notify_health(self, state: str, reason: str) -> None:
        with self._health_lock:
            listeners = list(self._health_listeners)
        for cb in listeners:
            try:
                cb(state, reason)
            except Exception:
                pass

    def _record_request_success(self, source: str = "") -> None:
        changed = False
        with self._health_lock:
            if source:
                self._source_failures.pop(source, None)
            self._consecutive_host_failures = 0
            self._host_cooldown_until = 0.0
            if self._service_state != "ok" or self._service_reason:
                self._service_state = "ok"
                self._service_reason = ""
                changed = True
        if changed:
            self._notify_health("ok", "")

    def _record_request_failure(
        self,
        *,
        source: str = "",
        reason: str = "",
        host_wide: bool = True,
        trip_host_immediately: bool = False,
        force_notify: bool = False,
    ) -> None:
        now = time.monotonic()
        notify_payload: tuple[str, str] | None = None
        with self._health_lock:
            if source:
                prev_cnt, _ = self._source_failures.get(source, (0, 0.0))
                cnt = prev_cnt + 1
                until = (now + _SOURCE_COOLDOWN_SEC) if cnt >= 2 else 0.0
                self._source_failures[source] = (cnt, until)
            if host_wide:
                self._consecutive_host_failures += 1
                if trip_host_immediately or self._consecutive_host_failures >= 2:
                    self._host_cooldown_until = max(self._host_cooldown_until, now + _HOST_COOLDOWN_SEC)
                new_state = "offline"
            else:
                new_state = self._service_state if self._service_state == "offline" else "degraded"
            if force_notify or new_state != self._service_state or reason != self._service_reason:
                self._service_state = new_state
                self._service_reason = reason
                notify_payload = (new_state, reason)
        if notify_payload is not None:
            self._notify_health(*notify_payload)

    def _is_source_cooled_down(self, source: str) -> bool:
        if not source:
            return False
        now = time.monotonic()
        with self._health_lock:
            entry = self._source_failures.get(source)
            if entry is None:
                return False
            _, until = entry
            if until > now:
                return True
            if until > 0.0:
                self._source_failures.pop(source, None)
            return False

    def _host_cooldown_remaining(self) -> float:
        with self._health_lock:
            return max(0.0, self._host_cooldown_until - time.monotonic())

    def clear_retry_cooldowns(self) -> None:
        """Clear host/source cooldown timers before a manual retry while keeping the current outage status visible."""
        with self._health_lock:
            self._consecutive_host_failures = 0
            self._host_cooldown_until = 0.0
            self._source_failures.clear()

    def reset_service_health(self) -> None:
        """Clear host circuit-breaker, per-source cooldowns, and service health status."""
        changed = False
        with self._health_lock:
            self._consecutive_host_failures = 0
            self._host_cooldown_until = 0.0
            self._source_failures.clear()
            if self._service_state != "ok" or self._service_reason:
                self._service_state = "ok"
                self._service_reason = ""
                changed = True
        if changed:
            self._notify_health("ok", "")

    def check_connection(self, cancel_event: threading.Event | None = None) -> tuple[bool, str]:
        """Run one lightweight non-cached connectivity check against GD API without clearing outage status upfront."""
        self.clear_retry_cooldowns()
        try:
            self._request_json_with_meta(
                {
                    "types": "search",
                    "source": "netease",
                    "name": "test",
                    "count": 1,
                    "pages": 1,
                },
                cancel_event=cancel_event,
                bypass_cache=True,
                max_server_retries=0,
                max_rate_limit_retries=0,
                bypass_health_guard=True,
            )
            return True, "GD API 連線已恢復正常"
        except DownloadCancelledError:
            raise
        except Exception as exc:
            msg, short_reason, _, _ = format_gd_error_message(exc)
            self._record_request_failure(
                source="netease",
                reason=short_reason or msg,
                host_wide=True,
                force_notify=True,
            )
            return False, msg

    def trim_memory_caches(self, *, keep_cover_keys: set[tuple[Any, ...]] | None = None) -> tuple[int, int]:
        """Release cached high-res cover bytes and expired JSON entries to reduce idle RAM footprint."""
        now = time.monotonic()
        kept_keys = keep_cover_keys or set()
        dropped_covers = 0
        dropped_json = 0
        with self._cache_lock:
            for k in list(self._cover_cache.keys()):
                if k not in kept_keys:
                    self._cover_cache.pop(k, None)
                    dropped_covers += 1
            for k, (exp, _) in list(self._cache.items()):
                if now > exp:
                    self._cache.pop(k, None)
                    dropped_json += 1
        return dropped_covers, dropped_json

    def _cache_store_for(self, key: tuple[Any, ...]) -> tuple[OrderedDict[tuple[Any, ...], tuple[float, Any]], int]:
        if key and key[0] == "cover":
            return self._cover_cache, self._max_cover_entries
        return self._cache, self._max_cache_entries

    def _cache_get(self, key: tuple[Any, ...]) -> Any | None:
        now = time.monotonic()
        store, _ = self._cache_store_for(key)
        with self._cache_lock:
            entry = store.get(key)
            if entry is None:
                return None
            expires_at, val = entry
            if now > expires_at:
                store.pop(key, None)
                return None
            store.move_to_end(key)
            return val

    def _cache_set(
        self,
        key: tuple[Any, ...],
        value: Any,
        *,
        ttl_sec: float | None = None,
    ) -> None:
        now = time.monotonic()
        effective_ttl = self.cache_ttl_sec if ttl_sec is None else float(ttl_sec)
        store, cap = self._cache_store_for(key)
        with self._cache_lock:
            store[key] = (now + effective_ttl, value)
            store.move_to_end(key)
            if len(store) > cap:
                expired = [k for k, (exp, _) in store.items() if now > exp]
                for k in expired:
                    store.pop(k, None)
                while len(store) > cap:
                    store.popitem(last=False)

    def invalidate_track_audio_cache(
        self,
        source: str,
        track_id: str,
        br: int | None = None,
    ) -> None:
        """Drop cached signed audio URL and probe results for a track (all bitrates when `br` is None)."""
        target_brs = (int(br),) if br is not None else GD_VALID_BRS
        with self._cache_lock:
            for b in target_brs:
                self._cache.pop(("probe", source, track_id, b), None)
                url_params = {"types": "url", "source": source, "id": track_id, "br": b}
                url_key = ("json", tuple(sorted((k, str(v)) for k, v in url_params.items())))
                self._cache.pop(url_key, None)

    def _request_json_with_meta(
        self,
        params: dict[str, Any],
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        ttl_sec: float | None = None,
        bypass_cache: bool = False,
        max_server_retries: int = 1,
        max_rate_limit_retries: int | None = None,
        reserve_slots: int = 0,
        bypass_health_guard: bool = False,
    ) -> tuple[Any, bool]:
        _ensure_httpx()
        cache_key = ("json", tuple(sorted((k, str(v)) for k, v in params.items())))
        if not bypass_cache:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached, True

        src_id = str(params.get("source") or "")
        if not bypass_health_guard:
            cd_rem = self._host_cooldown_remaining()
            if cd_rem > 0.0:
                _, reason = self.get_service_health()
                suffix = f"（{reason}）" if reason else ""
                raise GDServiceUnavailableError(
                    f"GD API 暫時無法連線{suffix}，請稍後點擊重試",
                    source=src_id,
                    reason=reason or "服務暫時中斷",
                    host_wide=True,
                )

        # Cumulative 66s ceiling spans GD's 60s sliding window so high-hit-rate callers do not give up prematurely
        all_rl_backoffs = (3.0, 6.0, 12.0, 20.0, 25.0)
        if max_rate_limit_retries is None:
            rate_limit_backoffs = all_rl_backoffs
        else:
            rate_limit_backoffs = all_rl_backoffs[: max(0, int(max_rate_limit_retries))]
        server_retry_cap = max(0, int(max_server_retries))
        bucket = self.API_BUCKET
        rl_retries = 0
        srv_retries = 0
        last_exc: Exception | None = None

        def _next_429_delay(resp_obj: httpx.Response, attempt_idx: int) -> float:
            base = rate_limit_backoffs[attempt_idx]
            if resp_obj.headers.get("Retry-After"):
                return self._compute_retry_delay(resp_obj, base)
            delay_val = self._compute_retry_delay(resp_obj, base)
            if attempt_idx >= 1:
                used_cnt, lim_cnt, _ = self.rate_limiter.get_status(bucket=bucket)
                if used_cnt >= lim_cnt:
                    next_rel = self.rate_limiter.next_release_sec(bucket=bucket)
                    if next_rel > delay_val:
                        delay_val = min(next_rel + 0.5, 62.0)
            return delay_val

        while True:
            self.rate_limiter.acquire(
                cancel_event=cancel_event,
                wait_cb=wait_cb,
                bucket=bucket,
                reserve_slots=reserve_slots,
            )
            # Re-check cache in case a concurrent caller populated the same key while waiting
            if not bypass_cache:
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return cached, True
            try:
                resp = self.api_client.get(GD_API_URL, params=params)
                if resp.status_code == 429 and rl_retries < len(rate_limit_backoffs):
                    delay = _next_429_delay(resp, rl_retries)
                    rl_retries += 1
                    self.rate_limiter.record_server_cooldown(delay, bucket=bucket)
                    if wait_cb is not None and delay >= 1.5:
                        wait_cb(delay)
                    RateLimiter._sleep_cancellable(delay, cancel_event)
                    self.rate_limiter.clear_server_cooldown(bucket=bucket)
                    continue
                if resp.status_code in (502, 503, 504) and srv_retries < server_retry_cap:
                    delay = self._compute_retry_delay(resp, 1.2)
                    srv_retries += 1
                    if wait_cb is not None and delay >= 1.0:
                        wait_cb(delay)
                    RateLimiter._sleep_cancellable(delay, cancel_event)
                    continue
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError as json_exc:
                    msg, reason, code, host_wide = format_gd_error_message(json_exc, status_code=resp.status_code)
                    self._record_request_failure(source=src_id, reason=reason, host_wide=host_wide, force_notify=True)
                    raise GDServiceUnavailableError(
                        msg,
                        status_code=code,
                        source=src_id,
                        reason=reason,
                        host_wide=host_wide,
                    ) from json_exc
                self._record_request_success(src_id)
                self._cache_set(cache_key, data, ttl_sec=ttl_sec)
                return data, False
            except DownloadCancelledError:
                raise
            except GDServiceUnavailableError:
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if srv_retries < server_retry_cap:
                    srv_retries += 1
                    delay = 1.2 * random.uniform(0.85, 1.15)
                    RateLimiter._sleep_cancellable(delay, cancel_event)
                    continue
                msg, reason, code, host_wide = format_gd_error_message(exc)
                self._record_request_failure(source=src_id, reason=reason, host_wide=host_wide, force_notify=True)
                raise GDServiceUnavailableError(
                    msg,
                    status_code=code,
                    source=src_id,
                    reason=reason,
                    host_wide=host_wide,
                ) from exc
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                code = exc.response.status_code
                if code == 429 and rl_retries < len(rate_limit_backoffs):
                    delay = _next_429_delay(exc.response, rl_retries)
                    rl_retries += 1
                    self.rate_limiter.record_server_cooldown(delay, bucket=bucket)
                    if wait_cb is not None and delay >= 1.5:
                        wait_cb(delay)
                    RateLimiter._sleep_cancellable(delay, cancel_event)
                    self.rate_limiter.clear_server_cooldown(bucket=bucket)
                    continue
                if code in (502, 503, 504) and srv_retries < server_retry_cap:
                    delay = self._compute_retry_delay(exc.response, 1.2)
                    srv_retries += 1
                    if wait_cb is not None and delay >= 1.0:
                        wait_cb(delay)
                    RateLimiter._sleep_cancellable(delay, cancel_event)
                    continue
                msg, reason, st_code, host_wide = format_gd_error_message(exc)
                self._record_request_failure(source=src_id, reason=reason, host_wide=host_wide, force_notify=True)
                raise GDServiceUnavailableError(
                    msg,
                    status_code=st_code,
                    source=src_id,
                    reason=reason,
                    host_wide=host_wide,
                ) from exc

        if last_exc is not None:
            raise last_exc
        raise GDServiceUnavailableError("GD API 請求失敗")

    @staticmethod
    def _compute_retry_delay(resp: httpx.Response, base_backoff: float) -> float:
        raw_ra = resp.headers.get("Retry-After")
        if raw_ra:
            cleaned = raw_ra.strip()
            try:
                sec = float(cleaned)
                if sec >= 0:
                    return min(sec, 65.0)
            except ValueError:
                try:
                    dt = parsedate_to_datetime(cleaned)
                    delta = dt.timestamp() - time.time()
                    if delta > 0:
                        return min(delta, 65.0)
                except Exception:
                    pass
        return base_backoff * random.uniform(0.85, 1.15)

    def _request_json(
        self,
        params: dict[str, Any],
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        ttl_sec: float | None = None,
        bypass_cache: bool = False,
        max_server_retries: int = 1,
        max_rate_limit_retries: int | None = None,
        reserve_slots: int = 0,
        bypass_health_guard: bool = False,
    ) -> Any:
        data, _ = self._request_json_with_meta(
            params,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
            ttl_sec=ttl_sec,
            bypass_cache=bypass_cache,
            max_server_retries=max_server_retries,
            max_rate_limit_retries=max_rate_limit_retries,
            reserve_slots=reserve_slots,
            bypass_health_guard=bypass_health_guard,
        )
        return data

    def search(
        self,
        keyword: str,
        source: str = "netease",
        count: int = 10,
        page: int = 1,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        max_server_retries: int = 1,
        max_rate_limit_retries: int | None = None,
        reserve_slots: int = 0,
        bypass_health_guard: bool = False,
    ) -> list[GDTrack]:
        """Search songs on a single GD source (e.g. `joox`, `netease`, `bilibili`, `qobuz`)."""
        clean_kw = unicodedata.normalize("NFC", keyword).strip()
        if not clean_kw:
            return []
        clean_source = normalize_gd_source_id(source)
        if not clean_source:
            raise ValueError(f"不支援的 GD 音源代碼: {source}")

        data = self._request_json(
            {
                "types": "search",
                "source": clean_source,
                "name": clean_kw,
                "count": count,
                "pages": page,
            },
            cancel_event=cancel_event,
            wait_cb=wait_cb,
            max_server_retries=max_server_retries,
            max_rate_limit_retries=max_rate_limit_retries,
            reserve_slots=reserve_slots,
            bypass_health_guard=bypass_health_guard,
        )
        if not isinstance(data, list):
            return []

        tracks: list[GDTrack] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            artists_raw = item.get("artist") or []
            if isinstance(artists_raw, str):
                artists = [unicodedata.normalize("NFC", artists_raw).strip()]
            elif isinstance(artists_raw, list):
                artists = [
                    unicodedata.normalize("NFC", str(a)).strip()
                    for a in artists_raw
                    if str(a).strip()
                ]
            else:
                artists = []

            fallback_source = clean_source
            if fallback_source.endswith("_album"):
                fallback_source = fallback_source[:-6]
            elif fallback_source.endswith("_playlist"):
                fallback_source = fallback_source[:-9]

            tracks.append(
                GDTrack(
                    id=str(item.get("id") or ""),
                    name=unicodedata.normalize("NFC", str(item.get("name") or "")),
                    artists=artists,
                    album=unicodedata.normalize("NFC", str(item.get("album") or "")),
                    pic_id=str(item.get("pic_id") or ""),
                    lyric_id=str(item.get("lyric_id") or item.get("id") or ""),
                    source=str(item.get("source") or fallback_source),
                )
            )
        return tracks

    def search_album(
        self,
        keyword: str,
        source: str = "netease",
        count: int = 20,
        page: int = 1,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Search and expand full album tracklists via GD API ``*_album`` endpoints."""
        clean_source = normalize_gd_source_id(source)
        if not clean_source:
            raise ValueError(f"不支援的 GD 音源代碼: {source}")
        album_source = clean_source if clean_source.endswith("_album") else f"{clean_source}_album"
        return self.search(
            keyword,
            source=album_source,
            count=count,
            page=page,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )

    def fetch_playlist(
        self,
        playlist_id_or_url: str,
        *,
        source: str = "netease",
        count: int = 100,
        page: int = 1,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Fetch playlist tracks via GD API ``types=playlist`` (accepting URL or numeric ID)."""
        clean_source = normalize_gd_source_id(source) or "netease"
        playlist_id = extract_netease_playlist_id(playlist_id_or_url) or str(playlist_id_or_url or "").strip()
        if not playlist_id:
            return []
        data = self._request_json(
            {
                "types": "playlist",
                "source": clean_source,
                "id": playlist_id,
            },
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )
        raw_items: list[Any] = []
        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            pl = data.get("playlist")
            if isinstance(pl, dict) and isinstance(pl.get("tracks"), list):
                raw_items = pl["tracks"]
            elif isinstance(data.get("tracks"), list):
                raw_items = data["tracks"]

        tracks: list[GDTrack] = []
        limit = max(0, int(count))
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id") or "").strip()
            name = unicodedata.normalize("NFC", str(item.get("name") or "")).strip()
            if not tid or not name:
                continue

            artists_raw = item.get("artist") if "artist" in item else (item.get("ar") or item.get("artists") or [])
            artists: list[str] = []
            if isinstance(artists_raw, str):
                if artists_raw.strip():
                    artists = [unicodedata.normalize("NFC", artists_raw).strip()]
            elif isinstance(artists_raw, list):
                for a in artists_raw:
                    if isinstance(a, dict):
                        nm = str(a.get("name") or "").strip()
                    else:
                        nm = str(a or "").strip()
                    if nm:
                        artists.append(unicodedata.normalize("NFC", nm))

            al_raw = item.get("album") if "album" in item else item.get("al")
            album_name = ""
            pic_id = str(item.get("pic_id") or "").strip()
            if isinstance(al_raw, dict):
                album_name = unicodedata.normalize("NFC", str(al_raw.get("name") or "")).strip()
                if not pic_id:
                    pic_id = str(al_raw.get("pic_str") or al_raw.get("pic") or "").strip()
            elif al_raw is not None:
                album_name = unicodedata.normalize("NFC", str(al_raw)).strip()

            tracks.append(
                GDTrack(
                    id=tid,
                    name=name,
                    artists=artists,
                    album=album_name,
                    pic_id=pic_id,
                    lyric_id=str(item.get("lyric_id") or tid),
                    source=str(item.get("source") or clean_source),
                )
            )
            if limit > 0 and len(tracks) >= limit:
                break
        return tracks

    def search_sources(
        self,
        keyword: str,
        sources: Sequence[str],
        count: int = 8,
        expected_artist: str | None = None,
        expected_title: str | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Search across an ordered list of GD sources, score candidates, and rank studio matches first."""
        ordered: list[str] = []
        seen: set[str] = set()
        for src in sources:
            sid = normalize_gd_source_id(src)
            if sid and sid not in seen:
                seen.add(sid)
                ordered.append(sid)
        if not ordered:
            ordered = list(self.SUPPORTED_SOURCES)

        combined_ranked: list[tuple[GDTrack, int]] = []
        errors: list[Exception] = []
        partial_failures: list[tuple[str, str]] = []
        host_err_count = 0
        healthy_first = [s for s in ordered if not self._is_source_cooled_down(s)]
        cooled_sources = [s for s in ordered if self._is_source_cooled_down(s)]
        query_order = healthy_first + cooled_sources

        for idx, source in enumerate(query_order):
            # If cooled-down sources remain but healthy sources already returned matches, skip degraded ones
            if source in cooled_sources and combined_ranked:
                partial_failures.append((source, "暫時略過異常音源"))
                continue
            try:
                batch = self.search(
                    keyword,
                    source=source,
                    count=count,
                    page=1,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                    max_server_retries=0 if host_err_count > 0 else 1,
                    bypass_health_guard=(idx == 0 and host_err_count == 0 and self._host_cooldown_remaining() <= 0),
                )
                combined_ranked.extend((track, rank) for rank, track in enumerate(batch))
            except DownloadCancelledError:
                raise
            except Exception as exc:
                errors.append(exc)
                _, short_reason, _, is_host = format_gd_error_message(exc)
                partial_failures.append((source, short_reason))
                if is_host:
                    host_err_count += 1
                    # Two distinct sources hit host-wide 5xx/connect failure -> short-circuit remaining sources
                    if host_err_count >= 2 and not combined_ranked:
                        break

        self.last_partial_failures = partial_failures if combined_ranked else []
        if not combined_ranked and errors:
            _, short_reason, _, _ = format_gd_error_message(errors[0])
            self._record_request_failure(
                reason=short_reason or "GD 暫時無法連線",
                host_wide=True,
                force_notify=True,
            )
            raise errors[0]
        if combined_ranked and partial_failures:
            failed_srcs = "、".join(s for s, _ in partial_failures)
            self._record_request_failure(
                reason=f"{failed_srcs} 異常",
                host_wide=False,
                force_notify=True,
            )

        for track, _ in combined_ranked:
            score, penalized = score_gd_candidate(
                keyword,
                track,
                expected_artist=expected_artist,
                expected_title=expected_title,
            )
            track.match_score = score
            track.is_variant_penalized = penalized

        priority = {src: idx for idx, src in enumerate(ordered)}
        # Interleave per-source relevance rank on score ties so one source's tail never buries another source's top hit
        combined_ranked.sort(
            key=lambda item: (
                -item[0].match_score,
                1 if item[0].is_variant_penalized else 0,
                item[1],
                priority.get(item[0].source, len(ordered)),
            )
        )
        return [track for track, _ in combined_ranked]

    def search_both(
        self,
        keyword: str,
        count: int = 8,
        expected_artist: str | None = None,
        expected_title: str | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Search both joox and netease, score candidates accurately, and rank studio matches first."""
        return self.search_sources(
            keyword,
            self.SUPPORTED_SOURCES,
            count=count,
            expected_artist=expected_artist,
            expected_title=expected_title,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )

    def search_fast_for_local(
        self,
        keyword: str,
        count: int = 8,
        expected_artist: str | None = None,
        expected_title: str | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Query netease first; if top match >= 98.0 (unpenalized), skip joox to save batch quota."""
        combined_ranked: list[tuple[GDTrack, int]] = []
        errors: list[Exception] = []
        host_err_count = 0

        try:
            ne_tracks = self.search(
                keyword,
                source="netease",
                count=count,
                page=1,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
            ne_ranked = [(track, rank) for rank, track in enumerate(ne_tracks)]
            for track, _ in ne_ranked:
                score, penalized = score_gd_candidate(
                    keyword,
                    track,
                    expected_artist=expected_artist,
                    expected_title=expected_title,
                )
                track.match_score = score
                track.is_variant_penalized = penalized
            ne_sorted = sorted(ne_ranked, key=lambda item: (-item[0].match_score, 1 if item[0].is_variant_penalized else 0, item[1]))
            if ne_sorted and ne_sorted[0][0].match_score >= 98.0 and not ne_sorted[0][0].is_variant_penalized:
                return [track for track, _ in ne_sorted]
            combined_ranked.extend(ne_ranked)
        except DownloadCancelledError:
            raise
        except Exception as exc:
            errors.append(exc)
            _, _, _, is_host = format_gd_error_message(exc)
            if is_host:
                host_err_count += 1

        try:
            jx_tracks = self.search(
                keyword,
                source="joox",
                count=count,
                page=1,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
                max_server_retries=0 if host_err_count > 0 else 1,
            )
            jx_ranked = [(track, rank) for rank, track in enumerate(jx_tracks)]
            for track, _ in jx_ranked:
                score, penalized = score_gd_candidate(
                    keyword,
                    track,
                    expected_artist=expected_artist,
                    expected_title=expected_title,
                )
                track.match_score = score
                track.is_variant_penalized = penalized
            combined_ranked.extend(jx_ranked)
        except DownloadCancelledError:
            raise
        except Exception as exc:
            errors.append(exc)

        if not combined_ranked and errors:
            _, short_reason, _, _ = format_gd_error_message(errors[0])
            self._record_request_failure(
                reason=short_reason or "GD 暫時無法連線",
                host_wide=True,
                force_notify=True,
            )
            raise errors[0]

        combined_ranked.sort(
            key=lambda item: (
                -item[0].match_score,
                1 if item[0].is_variant_penalized else 0,
                item[1],
                0 if item[0].source == "joox" else 1,
            )
        )
        return [track for track, _ in combined_ranked]

    def _get_audio_url_internal(
        self,
        source: str,
        track_id: str,
        br: int = 999,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        bypass_cache: bool = False,
        reserve_slots: int = 0,
        max_rate_limit_retries: int | None = None,
    ) -> tuple[str, int, int, bool]:
        data, was_cached = self._request_json_with_meta(
            {
                "types": "url",
                "source": source,
                "id": track_id,
                "br": br,
            },
            cancel_event=cancel_event,
            wait_cb=wait_cb,
            ttl_sec=self.url_cache_ttl_sec,
            bypass_cache=bypass_cache,
            reserve_slots=reserve_slots,
            max_rate_limit_retries=max_rate_limit_retries,
        )
        if not isinstance(data, dict):
            return "", -1, 0, was_cached
        url = str(data.get("url") or "").strip()
        try:
            actual_br = int(data.get("br") or -1)
        except (TypeError, ValueError):
            actual_br = -1
        try:
            size = int(data.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if not url or actual_br == -1:
            return "", -1, 0, was_cached
        return url, actual_br, size, was_cached

    def get_audio_url(
        self,
        source: str,
        track_id: str,
        br: int = 999,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        bypass_cache: bool = False,
    ) -> tuple[str, int, int]:
        """Fetch direct stream URL, reported bitrate, and reported byte size from GD API."""
        url, actual_br, size, _ = self._get_audio_url_internal(
            source,
            track_id,
            br=br,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
            bypass_cache=bypass_cache,
        )
        return url, actual_br, size

    @staticmethod
    def _fallback_brs_for(source: str, requested_br: int) -> tuple[int, ...]:
        lower = [b for b in GD_VALID_BRS if b < requested_br]
        # JOOX maps br=740 identically to br=999 (F000...flac), so skip 740 to avoid a duplicate dead call
        if source == "joox" and requested_br == 999:
            lower = [b for b in lower if b != 740]
        return tuple(lower)

    def probe_track_audio(
        self,
        track: GDTrack,
        br: int = 999,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        allow_downgrade: bool = True,
        reserve_slots: int = 0,
        max_rate_limit_retries: int | None = None,
    ) -> GDTrack:
        """Resolve audio URL and verify real stream quality, optionally downgrading on dead CDN links."""
        _ensure_httpx()
        self._tls.last_probe_transient_error = False
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")
        cache_key = ("probe", track.source, track.id, br)
        cached = self._cache_get(cache_key)
        if cached is not None:
            url, quality = cached
            return replace(track, audio_url=url, quality=quality)

        transient_err = [False]

        def _probe_tier(req_br: int, failed_paths: set[str]) -> tuple[str, Any, bool]:
            """Return (url, quality, should_try_lower_tier)."""
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            try:
                url, actual_br, size, was_cached = self._get_audio_url_internal(
                    track.source,
                    track.id,
                    br=req_br,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                    reserve_slots=reserve_slots,
                    max_rate_limit_retries=max_rate_limit_retries,
                )
            except DownloadCancelledError:
                raise
            except (httpx.HTTPError, GDServiceUnavailableError):
                transient_err[0] = True
                return "", None, False
            except ValueError:
                return "", None, False

            if not url:
                return "", None, False
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")

            url_path = url.split("?", 1)[0]
            if url_path in failed_paths:
                return "", None, True

            try:
                quality = probe_remote_audio(
                    self.cdn_client,
                    url,
                    reported_br=actual_br,
                    reported_size=size,
                )
                return url, quality, False
            except DownloadCancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in _DEAD_URL_STATUS_CODES:
                    self.invalidate_track_audio_cache(track.source, track.id, br=req_br)
                    if was_cached:
                        try:
                            fresh_url, fresh_br, fresh_size, _ = self._get_audio_url_internal(
                                track.source,
                                track.id,
                                br=req_br,
                                cancel_event=cancel_event,
                                wait_cb=wait_cb,
                                bypass_cache=True,
                                reserve_slots=reserve_slots,
                                max_rate_limit_retries=max_rate_limit_retries,
                            )
                        except DownloadCancelledError:
                            raise
                        except (httpx.HTTPError, GDServiceUnavailableError):
                            transient_err[0] = True
                            fresh_url, fresh_br, fresh_size = "", -1, 0
                        except ValueError:
                            fresh_url, fresh_br, fresh_size = "", -1, 0
                        if fresh_url and fresh_url != url:
                            try:
                                quality = probe_remote_audio(
                                    self.cdn_client,
                                    fresh_url,
                                    reported_br=fresh_br,
                                    reported_size=fresh_size,
                                )
                                return fresh_url, quality, False
                            except DownloadCancelledError:
                                raise
                            except httpx.HTTPStatusError as exc2:
                                if exc2.response.status_code in _DEAD_URL_STATUS_CODES:
                                    self.invalidate_track_audio_cache(track.source, track.id, br=req_br)
                                    failed_paths.add(fresh_url.split("?", 1)[0])
                                    failed_paths.add(url_path)
                                    return "", None, True
                                if exc2.response.status_code in _RETRYABLE_STATUS_CODES or exc2.response.status_code >= 500:
                                    transient_err[0] = True
                                return "", None, False
                            except (httpx.TimeoutException, httpx.TransportError):
                                transient_err[0] = True
                                return "", None, False
                            except (httpx.HTTPError, ValueError):
                                return "", None, False
                    failed_paths.add(url_path)
                    return "", None, True
                if exc.response.status_code in _RETRYABLE_STATUS_CODES or exc.response.status_code >= 500:
                    transient_err[0] = True
                return "", None, False
            except (httpx.TimeoutException, httpx.TransportError):
                transient_err[0] = True
                return "", None, False
            except (httpx.HTTPError, ValueError):
                return "", None, False

        failed_paths: set[str] = set()
        url, quality, try_lower = _probe_tier(br, failed_paths)
        downgraded = False
        if not url and try_lower and allow_downgrade:
            for fb_br in self._fallback_brs_for(track.source, br):
                url, quality, try_lower = _probe_tier(fb_br, failed_paths)
                if url and quality is not None:
                    downgraded = True
                    break
                if not try_lower:
                    break

        self._tls.last_probe_transient_error = transient_err[0]
        if not url or quality is None:
            return replace(track, audio_url="", quality=None)

        if downgraded:
            quality = replace(quality, downgraded_from_br=br)

        self._cache_set(cache_key, (url, quality), ttl_sec=self.url_cache_ttl_sec)
        return replace(track, audio_url=url, quality=quality)

    def download_audio(
        self,
        url: str,
        dest_path: Path,
        progress_cb: Callable[[int, int | None], None] | None = None,
        cancel_event: threading.Event | None = None,
        *,
        pause_event: threading.Event | None = None,
        on_pause_change: Callable[[bool], None] | None = None,
        url_refresher: Callable[[int], str | None] | None = None,
        max_url_refreshes: int = 2,
        max_retries: int = 3,
        keep_part_on_error: bool = False,
        preserve_part_event: threading.Event | None = None,
    ) -> Path:
        """Stream-download remote audio with `.part` HTTP Range resume, pause/resume, and expired-URL refresh."""
        _ensure_httpx()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.with_name(dest_path.name + ".part")
        backoffs = (1.5, 3.0, 6.0)
        attempts = max(1, int(max_retries) + 1)
        refresh_cap = max(0, int(max_url_refreshes))

        def _wait_if_paused() -> bool:
            if pause_event is None or not pause_event.is_set():
                return False
            if on_pause_change is not None:
                on_pause_change(True)
            try:
                while pause_event.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消下載")
                    time.sleep(0.15)
            finally:
                if on_pause_change is not None:
                    on_pause_change(False)
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消下載")
            return True

        try:
            current_url = url
            attempt = 0
            consecutive_refreshes = 0
            expected_total_bytes: int | None = None

            while attempt < attempts:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("已取消下載")
                _wait_if_paused()

                resume_from = part_path.stat().st_size if part_path.is_file() else 0
                headers = {"Range": f"bytes={resume_from}-"} if resume_from > 0 else {}
                paused_mid_stream = False
                dead_status_code: int | None = None
                restart_from_zero = False

                try:
                    with self.cdn_client.stream("GET", current_url, headers=headers, follow_redirects=True) as resp:
                        if resp.status_code == 416 and resume_from > 0:
                            cr = resp.headers.get("Content-Range", "").strip()
                            m_unsat = _CONTENT_RANGE_UNSAT_RE.match(cr)
                            if m_unsat and int(m_unsat.group(1)) == resume_from:
                                if progress_cb:
                                    progress_cb(resume_from, resume_from)
                                part_path.replace(dest_path)
                                return dest_path
                            part_path.unlink(missing_ok=True)
                            expected_total_bytes = None
                            attempt += 1
                            if attempt < attempts:
                                continue
                            resp.raise_for_status()

                        if (
                            resp.status_code in _DEAD_URL_STATUS_CODES
                            and url_refresher is not None
                            and consecutive_refreshes < refresh_cap
                        ):
                            dead_status_code = resp.status_code
                        else:
                            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                                delay = self._compute_retry_delay(resp, backoffs[min(attempt, len(backoffs) - 1)])
                                attempt += 1
                                RateLimiter._sleep_cancellable(delay, cancel_event)
                                continue

                            resp.raise_for_status()

                            cl_raw = resp.headers.get("Content-Length", "")
                            cl_int = int(cl_raw) if cl_raw.isdigit() else None

                            open_mode = "wb"
                            downloaded = 0
                            total_bytes = cl_int

                            if resp.status_code == 206 and resume_from > 0:
                                cr = resp.headers.get("Content-Range", "").strip()
                                m_cr = _CONTENT_RANGE_RE.match(cr)
                                if m_cr and int(m_cr.group(1)) == resume_from:
                                    if m_cr.group(3) != "*":
                                        total_bytes = int(m_cr.group(3))
                                    elif cl_int is not None:
                                        total_bytes = resume_from + cl_int
                                    else:
                                        total_bytes = None
                                    if (
                                        expected_total_bytes is not None
                                        and total_bytes is not None
                                        and total_bytes != expected_total_bytes
                                    ):
                                        # Refreshed URL points to a different file size; restart cleanly from byte 0
                                        part_path.unlink(missing_ok=True)
                                        expected_total_bytes = None
                                        restart_from_zero = True
                                    else:
                                        open_mode = "ab"
                                        downloaded = resume_from
                                else:
                                    # Server returned unexpected range start; restart cleanly from byte 0
                                    part_path.unlink(missing_ok=True)
                                    expected_total_bytes = None
                                    restart_from_zero = True
                            elif total_bytes is not None:
                                expected_total_bytes = total_bytes

                            if not restart_from_zero:
                                if total_bytes is not None and expected_total_bytes is None:
                                    expected_total_bytes = total_bytes
                                if progress_cb:
                                    progress_cb(downloaded, total_bytes)

                                with part_path.open(open_mode) as fh:
                                    for chunk in resp.iter_bytes():
                                        if cancel_event is not None and cancel_event.is_set():
                                            raise DownloadCancelledError("已取消下載")
                                        if pause_event is not None and pause_event.is_set():
                                            fh.flush()
                                            paused_mid_stream = True
                                            break
                                        if not chunk:
                                            continue
                                        fh.write(chunk)
                                        downloaded += len(chunk)
                                        consecutive_refreshes = 0
                                        if progress_cb:
                                            progress_cb(downloaded, total_bytes)
                                        if pause_event is not None and pause_event.is_set():
                                            fh.flush()
                                            paused_mid_stream = True
                                            break
                                    if (
                                        not paused_mid_stream
                                        and pause_event is not None
                                        and pause_event.is_set()
                                        and (total_bytes is None or downloaded < total_bytes)
                                    ):
                                        fh.flush()
                                        paused_mid_stream = True

                                if not paused_mid_stream and total_bytes is not None and downloaded < total_bytes:
                                    raise httpx.RemoteProtocolError(
                                        f"下載未完整（{format_bytes(downloaded)} / {format_bytes(total_bytes)}）"
                                    )

                    if dead_status_code is not None:
                        assert url_refresher is not None
                        fresh_url = url_refresher(dead_status_code)
                        if not fresh_url or fresh_url == current_url:
                            raise RuntimeError(f"音訊串流連結已失效（HTTP {dead_status_code}），無法重新取得")
                        current_url = fresh_url
                        consecutive_refreshes += 1
                        continue

                    if restart_from_zero:
                        attempt += 1
                        continue

                    if paused_mid_stream:
                        _wait_if_paused()
                        continue

                    part_path.replace(dest_path)
                    return dest_path
                except (DownloadCancelledError, GDServiceUnavailableError):
                    raise
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    if attempt + 1 < attempts:
                        base_wait = backoffs[min(attempt, len(backoffs) - 1)]
                        attempt += 1
                        RateLimiter._sleep_cancellable(base_wait * random.uniform(0.85, 1.15), cancel_event)
                        continue
                    raise exc
                except httpx.HTTPStatusError as exc:
                    if (
                        exc.response.status_code in _DEAD_URL_STATUS_CODES
                        and url_refresher is not None
                        and consecutive_refreshes < refresh_cap
                    ):
                        fresh_url = url_refresher(exc.response.status_code)
                        if not fresh_url or fresh_url == current_url:
                            raise
                        current_url = fresh_url
                        consecutive_refreshes += 1
                        continue
                    if exc.response.status_code in _RETRYABLE_STATUS_CODES and attempt + 1 < attempts:
                        delay = self._compute_retry_delay(exc.response, backoffs[min(attempt, len(backoffs) - 1)])
                        attempt += 1
                        RateLimiter._sleep_cancellable(delay, cancel_event)
                        continue
                    raise
            raise RuntimeError("音訊下載重試次數已達上限")
        except DownloadCancelledError:
            preserve = preserve_part_event is not None and preserve_part_event.is_set()
            if not preserve and part_path.exists():
                part_path.unlink(missing_ok=True)
            raise
        except Exception:
            if not keep_part_on_error and part_path.exists():
                part_path.unlink(missing_ok=True)
            raise

    @staticmethod
    def _upgrade_cover_urls(source: str, url: str) -> list[str]:
        """Return ordered high-resolution cover URL candidates for each supported platform."""
        if not url:
            return []
        src = str(source or "").strip().lower()
        if src.endswith("_album"):
            src = src[:-6]
        candidates: list[str] = []

        if src == "qobuz" and _QOBUZ_SIZE_RE.search(url):
            for suffix in ("_org.jpg", "_max.jpg", "_600.jpg"):
                cand = _QOBUZ_SIZE_RE.sub(suffix, url)
                if cand != url and cand not in candidates:
                    candidates.append(cand)
        elif src == "netease" and "?param=" in url:
            candidates.append(url.split("?param=", 1)[0])
        elif src == "joox" and (url.endswith("/500") or url.endswith("/300")):
            candidates.append(url.rsplit("/", 1)[0] + "/1000")
        elif src == "apple" and _APPLE_SIZE_RE.search(url):
            for spec in ("/3000x3000bb.jpg", "/10000x10000bb.jpg"):
                cand = _APPLE_SIZE_RE.sub(spec, url)
                if cand != url and cand not in candidates:
                    candidates.append(cand)
        elif src == "tidal" and _TIDAL_SIZE_RE.search(url):
            cand = _TIDAL_SIZE_RE.sub("/1280x1280.jpg", url)
            if cand != url:
                candidates.append(cand)
        return candidates

    def _download_valid_cover(
        self,
        url: str,
        *,
        min_dim: int = 64,
        source_label: str = "",
    ) -> CoverArt | None:
        try:
            resp = self.cdn_client.get(url, follow_redirects=True)
            resp.raise_for_status()
            ctype = (resp.headers.get("content-type") or "").lower()
            if ctype and not ctype.startswith("image/") and "octet-stream" not in ctype:
                return None
            raw = resp.content
            if not raw:
                return None
            _, mime, width, height = validate_and_probe_image(raw)
            if width < min_dim or height < min_dim:
                return None
            return CoverArt(
                data=raw,
                mime=mime,
                width=width,
                height=height,
                source_url=url,
                source_label=source_label,
            )
        except Exception:
            return None

    def _fetch_netease_public_cover(
        self,
        track: GDTrack,
        counterparts: Sequence[GDTrack] = (),
        *,
        cancel_event: threading.Event | None = None,
    ) -> CoverArt | None:
        """Fetch original-resolution NetEase album artwork directly from NetEase public endpoints (zero GD quota)."""
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")

        ne_id = ""
        if track.source == "netease" and str(track.id or "").strip().isdigit():
            ne_id = str(track.id).strip()
        else:
            for alt in counterparts:
                if alt.source == "netease" and str(alt.id or "").strip().isdigit():
                    ne_id = str(alt.id).strip()
                    break

        art_k = normalize_compact(track.artist_str)
        alb_k = normalize_compact(track.album) if track.album.strip() else ""
        song_k = normalize_compact(track.name)
        alb_cache_key = ("cover", "pub_ne_alb", art_k, alb_k) if alb_k else None
        cache_key = ("cover", "pub_ne", ne_id) if ne_id else ("cover", "pub_ne_meta", art_k, alb_k or song_k)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        if alb_cache_key is not None:
            alb_cached = self._cache_get(alb_cache_key)
            if alb_cached is not None:
                self._cache_set(cache_key, alb_cached, ttl_sec=self.url_cache_ttl_sec)
                return alb_cached

        if not ne_id:
            query = f"{track.artist_str} {track.name}".strip()
            if not query:
                return None
            try:
                resp = self.cdn_client.get(
                    "https://music.163.com/api/search/get",
                    params={"s": query, "type": 1, "limit": 5},
                    follow_redirects=True,
                    timeout=8.0,
                )
                resp.raise_for_status()
                payload = resp.json()
            except Exception:
                return None
            songs = ((payload.get("result") or {}).get("songs") or []) if isinstance(payload, dict) else []
            want_title = song_k
            want_artist = art_k
            want_album = alb_k
            best_score = -1
            for item in songs:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                cand_title = normalize_compact(str(item.get("name") or ""))
                if not cand_title:
                    continue
                score = 0
                if want_title and cand_title == want_title:
                    score += 60
                elif want_title and (want_title in cand_title or cand_title in want_title):
                    score += 35
                else:
                    continue
                arts = " ".join(
                    str(a.get("name") or "")
                    for a in (item.get("artists") or [])
                    if isinstance(a, dict)
                )
                cand_art = normalize_compact(arts)
                if want_artist and cand_art and (want_artist in cand_art or cand_art in want_artist):
                    score += 25
                cand_alb = normalize_compact(str((item.get("album") or {}).get("name") or ""))
                if want_album and cand_alb and (want_album in cand_alb or cand_alb in want_album):
                    score += 15
                if score > best_score:
                    best_score = score
                    ne_id = str(item.get("id"))

        if not ne_id:
            return None
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")

        try:
            resp = self.cdn_client.get(
                "https://music.163.com/api/song/detail/",
                params={"ids": f"[{ne_id}]"},
                follow_redirects=True,
                timeout=8.0,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            return None

        songs = payload.get("songs") if isinstance(payload, dict) else None
        if not isinstance(songs, list) or not songs or not isinstance(songs[0], dict):
            return None
        pic_url = str((songs[0].get("album") or {}).get("picUrl") or "").strip()
        if not pic_url:
            return None
        if "?param=" in pic_url:
            pic_url = pic_url.split("?param=", 1)[0]
        if pic_url.startswith("http://"):
            pic_url = "https://" + pic_url[len("http://"):]

        art = self._download_valid_cover(pic_url, min_dim=200, source_label="網易雲")
        if art is not None:
            self._cache_set(cache_key, art, ttl_sec=self.url_cache_ttl_sec)
            if alb_cache_key is not None:
                self._cache_set(alb_cache_key, art, ttl_sec=self.url_cache_ttl_sec)
        return art

    def _fetch_itunes_public_cover(
        self,
        track: GDTrack,
        *,
        cancel_event: threading.Event | None = None,
    ) -> CoverArt | None:
        """Fetch high-res artwork from the public iTunes Search API (zero GD quota)."""
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")
        query = f"{track.artist_str} {track.name}".strip()
        if not query:
            return None
        art_k = normalize_compact(track.artist_str)
        alb_k = normalize_compact(track.album) if track.album.strip() else ""
        song_k = normalize_compact(track.name)
        cache_key = ("cover", "pub_itunes", art_k, alb_k or song_k)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached

        try:
            resp = self.cdn_client.get(
                "https://itunes.apple.com/search",
                params={"term": query, "entity": "song", "limit": 5},
                follow_redirects=True,
                timeout=8.0,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            return None

        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list) or not results:
            return None

        want_title = song_k
        want_artist = art_k
        want_album = alb_k
        best_url = ""
        best_score = -1
        for item in results:
            if not isinstance(item, dict):
                continue
            art_url = str(item.get("artworkUrl100") or item.get("artworkUrl60") or "").strip()
            if not art_url:
                continue
            cand_title = normalize_compact(str(item.get("trackName") or ""))
            cand_artist = normalize_compact(str(item.get("artistName") or ""))
            cand_album = normalize_compact(str(item.get("collectionName") or ""))
            score = 0
            if want_title and cand_title and (want_title == cand_title or want_title in cand_title or cand_title in want_title):
                score += 60 if want_title == cand_title else 35
            if want_artist and cand_artist and (want_artist == cand_artist or want_artist in cand_artist or cand_artist in want_artist):
                score += 30
            if want_album and cand_album and (want_album in cand_album or cand_album in want_album):
                score += 15
            # Require at least title OR artist+album signal so unrelated tracks are ignored
            if score < 30:
                continue
            if score > best_score:
                best_score = score
                best_url = art_url

        if not best_url:
            return None

        art: CoverArt | None = None
        for spec in ("/1200x1200bb.jpg", "/600x600bb.jpg"):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            cand_url = _APPLE_SIZE_RE.sub(spec, best_url) if _APPLE_SIZE_RE.search(best_url) else best_url
            art = self._download_valid_cover(cand_url, min_dim=200, source_label="iTunes")
            if art is not None:
                break

        if art is not None:
            self._cache_set(cache_key, art, ttl_sec=self.url_cache_ttl_sec)
        return art

    def fetch_cover_candidates(
        self,
        track: GDTrack,
        counterparts: Sequence[GDTrack] = (),
        *,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        allow_gd_fallback: bool = True,
    ) -> list[CoverArt]:
        """Fetch covers from public hosts first (NetEase priority, then iTunes), falling back to GD API only if both fail."""
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")

        # Use daemon threads (instead of blocking ThreadPoolExecutor) so cancellation and exit never stall on slow hosts
        results: dict[str, CoverArt | None] = {"ne": None, "it": None}
        cancelled_flag = [False]
        done_ne = threading.Event()
        done_it = threading.Event()

        def _run_ne() -> None:
            try:
                results["ne"] = self._fetch_netease_public_cover(track, counterparts, cancel_event=cancel_event)
            except DownloadCancelledError:
                cancelled_flag[0] = True
            except Exception:
                results["ne"] = None
            finally:
                done_ne.set()

        def _run_it() -> None:
            try:
                results["it"] = self._fetch_itunes_public_cover(track, cancel_event=cancel_event)
            except DownloadCancelledError:
                cancelled_flag[0] = True
            except Exception:
                results["it"] = None
            finally:
                done_it.set()

        threading.Thread(target=_run_ne, name="CoverFetch-NE", daemon=True).start()
        threading.Thread(target=_run_it, name="CoverFetch-IT", daemon=True).start()

        deadline = time.monotonic() + 12.0
        while not (done_ne.is_set() and done_it.is_set()):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            if not done_ne.is_set():
                done_ne.wait(timeout=min(0.05, remaining))
            elif not done_it.is_set():
                done_it.wait(timeout=min(0.05, remaining))

        if cancelled_flag[0] or (cancel_event is not None and cancel_event.is_set()):
            raise DownloadCancelledError("已取消")

        ne_cover = results["ne"]
        itunes_cover = results["it"]

        candidates: list[CoverArt] = []
        seen_hashes: set[bytes] = set()
        # Strict priority: NetEase first, then iTunes
        for art in (ne_cover, itunes_cover):
            if art is None:
                continue
            digest = hashlib.sha256(art.data).digest()
            if digest not in seen_hashes:
                seen_hashes.add(digest)
                candidates.append(art)

        if candidates or not allow_gd_fallback:
            return candidates

        # Fallback to GD API types=pic ONLY when both public cover hosts yielded nothing
        gd_targets: list[GDTrack] = [track]
        for alt in counterparts:
            if alt.pic_id and (alt.source != track.source or alt.pic_id != track.pic_id):
                gd_targets.append(alt)
        # Prefer NetEase GD cover first if multiple counterparts exist
        gd_targets.sort(key=lambda t: (0 if t.source == "netease" else 1))
        for tgt in gd_targets:
            if not tgt.pic_id:
                continue
            alb_key = f"{tgt.artist_str}|{tgt.album}" if tgt.album.strip() else None
            gd_art = self.get_best_cover(
                tgt.source,
                tgt.pic_id,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
                album_key=alb_key,
            )
            if gd_art is not None:
                digest = hashlib.sha256(gd_art.data).digest()
                if digest not in seen_hashes:
                    seen_hashes.add(digest)
                    candidates.append(gd_art)
                break
        return candidates

    def get_best_cover(
        self,
        source: str,
        pic_id: str,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        album_key: str | None = None,
    ) -> CoverArt | None:
        """Fetch cover URL via GD API and upgrade to highest native original resolution with album caching."""
        _ensure_httpx()
        if not pic_id:
            return None
        cache_key = ("cover", source, pic_id)
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        album_cache_key = ("cover", "album", source, album_key.strip().lower()) if album_key and album_key.strip() else None
        if album_cache_key is not None:
            alb_cached = self._cache_get(album_cache_key)
            if alb_cached is not None:
                self._cache_set(cache_key, alb_cached)
                return alb_cached

        try:
            data = self._request_json(
                {
                    "types": "pic",
                    "source": source,
                    "id": pic_id,
                    "size": 500,
                },
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
        except DownloadCancelledError:
            raise
        except (httpx.HTTPError, ValueError, GDServiceUnavailableError):
            return None
        base_url = str(data.get("url") or "").strip() if isinstance(data, dict) else ""
        if not base_url:
            return None

        src_lbl = f"GD · {gd_source_label(source)}"
        art: CoverArt | None = None
        for upgraded_url in self._upgrade_cover_urls(source, base_url):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            art = self._download_valid_cover(upgraded_url, min_dim=200, source_label=src_lbl)
            if art is not None:
                break

        if art is None:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            art = self._download_valid_cover(base_url, min_dim=32, source_label=src_lbl)

        if art is not None:
            self._cache_set(cache_key, art)
            if album_cache_key is not None:
                self._cache_set(album_cache_key, art)
        return art

    def get_original_lyric(
        self,
        source: str,
        lyric_id: str,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> str:
        """Fetch GD fallback lyric keeping ONLY original `lyric` and discarding `tlyric`."""
        _ensure_httpx()
        if not lyric_id:
            return ""
        try:
            data = self._request_json(
                {
                    "types": "lyric",
                    "source": source,
                    "id": lyric_id,
                },
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
        except DownloadCancelledError:
            raise
        except (httpx.HTTPError, ValueError, GDServiceUnavailableError):
            return ""
        if not isinstance(data, dict):
            return ""
        return str(data.get("lyric") or "").strip()
