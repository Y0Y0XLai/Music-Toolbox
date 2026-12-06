"""Duplicate-download detection and embedded-tag validity guards for local matching."""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

from .matcher import detect_variant_tokens, normalize_compact, strip_benign_edition
from .models import GDQueueItem, GDTrack

_AUDIO_EXTS = frozenset({".flac", ".mp3", ".m4a", ".mp4", ".aac", ".wav", ".ogg", ".opus"})
_PLACEHOLDER_TAG_RE = re.compile(
    r"^(?:track\s*\d+|audio\s*\d+|song\s*\d+|untitled\s*\d*|\d+|unknown(?:\s+artist|\s+title)?|未知(?:歌手|藝術家|曲目|標題)?|群星|various\s+artists?)$",
    re.IGNORECASE,
)
_URL_TAG_RE = re.compile(r"(?:https?://|www\.|\.(?:com|net|org|cn|xyz|cc)\b)", re.IGNORECASE)


def is_valid_embedded_tag(value: str) -> bool:
    """Return True when an embedded metadata string is clean enough to drive GD lookup."""
    text = str(value or "").strip()
    if len(text) < 2:
        return False
    if _PLACEHOLDER_TAG_RE.fullmatch(text):
        return False
    if _URL_TAG_RE.search(text):
        return False
    bad_chars = text.count("\ufffd") + sum(1 for ch in text if 0x0080 <= ord(ch) <= 0x009F)
    if bad_chars > 0 and (bad_chars / len(text)) >= 0.2:
        return False
    return True


def build_local_search_query(
    local_path: Path,
    existing_meta: dict[str, str] | None,
    filename_fallback_fn: Callable[[Path], tuple[str, str | None, str | None]],
) -> tuple[str, str | None, str | None, str]:
    """Build local auto-match query prioritizing clean embedded tags over filename parsing.

    Returns ``(query, expected_artist, expected_title, origin)`` where ``origin`` is
    ``"tags"`` or ``"filename"``.
    """
    meta = existing_meta or {}
    raw_title = str(meta.get("title") or "").strip()
    raw_artist = str(meta.get("artist") or "").strip()

    if is_valid_embedded_tag(raw_title):
        valid_artist = raw_artist if is_valid_embedded_tag(raw_artist) else None
        query = f"{valid_artist} {raw_title}".strip() if valid_artist else raw_title
        return query, valid_artist, raw_title, "tags"

    query, exp_artist, exp_title = filename_fallback_fn(local_path)
    return query, exp_artist, exp_title, "filename"


def track_dedupe_key(title: str, artists: Sequence[str] = ()) -> tuple[str, str, frozenset[str]]:
    """Build a variant-aware normalized dedupe key preserving Live/Remix/Instrumental distinctions."""
    core_title = normalize_compact(strip_benign_edition(title))
    variants = frozenset(detect_variant_tokens(title))
    primary_artist = ""
    for art in artists:
        compact = normalize_compact(art)
        if compact:
            primary_artist = compact
            break
    return core_title, primary_artist, variants


def _stem_to_dedupe_key(stem: str) -> tuple[str, str, frozenset[str]]:
    for sep in (" - ", " — ", " – "):
        if sep in stem:
            left, right = stem.split(sep, 1)
            if left.strip() and right.strip():
                return track_dedupe_key(right.strip(), [left.strip()])
    return track_dedupe_key(stem, ())


def find_existing_duplicates(
    tracks: Sequence[GDTrack],
    *,
    output_dir: Path | None = None,
    queued_items: Sequence[GDQueueItem] = (),
) -> dict[str, str]:
    """Identify tracks that already exist in the active queue or target output directory.

    Returns a mapping ``{"{source}:{id}": reason_label}`` for UI badges and duplicate guards.
    """
    queued_ids: set[tuple[str, str]] = set()
    queued_keys: set[tuple[str, str, frozenset[str]]] = set()
    for item in queued_items:
        tr = item.track
        queued_ids.add((tr.source, tr.id))
        k = track_dedupe_key(tr.name, tr.artists)
        if k[0]:
            queued_keys.add(k)

    disk_keys: set[tuple[str, str, frozenset[str]]] = set()
    disk_title_only: set[tuple[str, frozenset[str]]] = set()
    if output_dir is not None and output_dir.is_dir():
        for entry in output_dir.rglob("*"):
            if entry.is_file() and entry.suffix.lower() in _AUDIO_EXTS:
                dk = _stem_to_dedupe_key(entry.stem)
                if dk[0]:
                    disk_keys.add(dk)
                    if not dk[1]:
                        disk_title_only.add((dk[0], dk[2]))

    hits: dict[str, str] = {}
    for tr in tracks:
        tid_key = f"{tr.source}:{tr.id}"
        if (tr.source, tr.id) in queued_ids:
            hits[tid_key] = "已在佇列中"
            continue
        tk = track_dedupe_key(tr.name, tr.artists)
        if tk[0] and tk in queued_keys:
            hits[tid_key] = "已在佇列中"
            continue
        if tk[0] and (tk in disk_keys or (tk[0], tk[2]) in disk_title_only):
            hits[tid_key] = "資料夾已有同名曲"
    return hits


class OutputDirIndex:
    """Thread-safe background cache of audio stems in `output_dir` for zero-lag duplicate badges."""

    def __init__(self, *, ttl_sec: float = 20.0) -> None:
        self._ttl_sec = max(2.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._dir: Path | None = None
        self._disk_keys: frozenset[tuple[str, str, frozenset[str]]] = frozenset()
        self._disk_title_only: frozenset[tuple[str, frozenset[str]]] = frozenset()
        self._scanned_at: float = 0.0
        self._scanning = False
        self._generation = 0

    def invalidate(self) -> None:
        """Mark the cached output directory index stale so the next refresh rescans."""
        with self._lock:
            self._scanned_at = 0.0
            self._generation += 1

    def clear(self) -> None:
        """Drop all cached keys (e.g. during tray deep sleep)."""
        with self._lock:
            self._disk_keys = frozenset()
            self._disk_title_only = frozenset()
            self._scanned_at = 0.0
            self._generation += 1

    @staticmethod
    def _scan_dir(output_dir: Path) -> tuple[frozenset[tuple[str, str, frozenset[str]]], frozenset[tuple[str, frozenset[str]]]]:
        disk_keys: set[tuple[str, str, frozenset[str]]] = set()
        disk_title_only: set[tuple[str, frozenset[str]]] = set()
        if output_dir.is_dir():
            try:
                for entry in output_dir.rglob("*"):
                    if entry.is_file() and entry.suffix.lower() in _AUDIO_EXTS:
                        dk = _stem_to_dedupe_key(entry.stem)
                        if dk[0]:
                            disk_keys.add(dk)
                            if not dk[1]:
                                disk_title_only.add((dk[0], dk[2]))
            except OSError:
                pass
        return frozenset(disk_keys), frozenset(disk_title_only)

    def refresh_sync(self, output_dir: Path) -> None:
        """Synchronously rebuild the cached index for `output_dir` (useful in tests)."""
        resolved = output_dir.resolve()
        keys, title_only = self._scan_dir(resolved)
        with self._lock:
            self._dir = resolved
            self._disk_keys = keys
            self._disk_title_only = title_only
            self._scanned_at = time.monotonic()

    def refresh_async(
        self,
        output_dir: Path,
        *,
        force: bool = False,
        on_ready: Callable[[], None] | None = None,
    ) -> bool:
        """Kick off a background daemon scan if cache is missing/stale; returns True if scan started."""
        resolved = output_dir.resolve()
        now = time.monotonic()
        with self._lock:
            same_dir = self._dir == resolved
            fresh = same_dir and self._scanned_at > 0.0 and (now - self._scanned_at) < self._ttl_sec
            if not force and (fresh or (same_dir and self._scanning)):
                return False
            self._dir = resolved
            self._scanning = True
            gen = self._generation

        def _worker() -> None:
            keys, title_only = self._scan_dir(resolved)
            notify = False
            with self._lock:
                if self._dir == resolved and self._generation == gen:
                    self._disk_keys = keys
                    self._disk_title_only = title_only
                    self._scanned_at = time.monotonic()
                    notify = True
                self._scanning = False
            if notify and on_ready is not None:
                try:
                    on_ready()
                except Exception:
                    pass

        threading.Thread(target=_worker, name="OutputDirIndex", daemon=True).start()
        return True

    def lookup(
        self,
        tracks: Sequence[GDTrack],
        *,
        output_dir: Path | None = None,
        queued_items: Sequence[GDQueueItem] = (),
    ) -> dict[str, str]:
        """Instant O(N) duplicate lookup using cached disk index + active queue (never touches disk)."""
        queued_ids: set[tuple[str, str]] = set()
        queued_keys: set[tuple[str, str, frozenset[str]]] = set()
        for item in queued_items:
            tr = item.track
            queued_ids.add((tr.source, tr.id))
            k = track_dedupe_key(tr.name, tr.artists)
            if k[0]:
                queued_keys.add(k)

        with self._lock:
            use_disk = output_dir is None or (self._dir is not None and self._dir == output_dir.resolve())
            disk_keys = self._disk_keys if use_disk else frozenset()
            disk_title_only = self._disk_title_only if use_disk else frozenset()

        hits: dict[str, str] = {}
        for tr in tracks:
            tid_key = f"{tr.source}:{tr.id}"
            if (tr.source, tr.id) in queued_ids:
                hits[tid_key] = "已在佇列"
                continue
            tk = track_dedupe_key(tr.name, tr.artists)
            if tk[0] and tk in queued_keys:
                hits[tid_key] = "已在佇列"
                continue
            if tk[0] and (tk in disk_keys or (tk[0], tk[2]) in disk_title_only):
                hits[tid_key] = "已擁有"
        return hits
