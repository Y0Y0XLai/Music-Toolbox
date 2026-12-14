"""Lightweight 5-track LRU local disk cache for smooth, zero-re-request audio preview playback."""

from __future__ import annotations

import atexit
import hashlib
import threading
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from .config import CACHE_PREVIEW_DIR_NAME, get_cache_path


def _cleanup_cache_at_exit(cache_ref: weakref.ReferenceType[PreviewAudioCache]) -> None:
    cache = cache_ref()
    if cache is not None:
        try:
            cache.clear(close=True)
        except Exception:
            pass


class PreviewAudioCache:
    """Thread-safe LRU disk cache keeping up to `max_entries` (default 5) prefetched preview audio files."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        max_entries: int = 5,
    ) -> None:
        self._dir = cache_dir if cache_dir is not None else get_cache_path(CACHE_PREVIEW_DIR_NAME)
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, Path] = OrderedDict()
        self._protected_paths: set[Path] = set()
        self._inflight_key: str | None = None
        self._inflight_cancel: threading.Event | None = None
        self._inflight_callbacks: list[Callable[[str, Path], None]] = []
        self._active_cancels: set[threading.Event] = set()
        self._threads: set[threading.Thread] = set()
        self._closed = False
        self._cleanup_orphan_files()
        atexit.register(_cleanup_cache_at_exit, weakref.ref(self))

    @property
    def cache_dir(self) -> Path:
        return self._dir

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def _cleanup_orphan_files(self) -> None:
        if not self._dir.is_dir():
            return
        for entry in list(self._dir.iterdir()):
            if entry.is_file():
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def make_key(source: str, track_id: str, br: int | str = "") -> str:
        return f"{str(source or '').strip().lower()}:{str(track_id or '').strip()}:{str(br or '').strip()}"

    @staticmethod
    def _safe_filename(key: str, ext: str) -> str:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        clean_ext = ext if ext.startswith(".") else f".{ext}" if ext else ".flac"
        clean_ext = "".join(ch for ch in clean_ext.lower() if ch.isalnum() or ch == ".") or ".flac"
        return f"prev_{digest}{clean_ext}"

    def set_protected_path(self, path: Path | str | None) -> None:
        """Mark the currently playing local cache path so LRU eviction skips deleting an in-use handle."""
        with self._lock:
            self._protected_paths.clear()
            if path:
                try:
                    self._protected_paths.add(Path(path).resolve())
                except OSError:
                    self._protected_paths.add(Path(path))

    def _is_protected_locked(self, path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        return resolved in self._protected_paths

    def get(self, key: str) -> Path | None:
        """Return cached local file for `key` if present and non-empty, refreshing LRU recency."""
        if not key:
            return None
        with self._lock:
            path = self._entries.get(key)
            if path is None:
                return None
            if not path.is_file() or path.stat().st_size <= 0:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return path

    def put_existing(self, key: str, path: Path) -> Path:
        """Register an existing file under `key` and evict oldest entries beyond `max_entries`."""
        with self._lock:
            old = self._entries.get(key)
            if old is not None and old != path and not self._is_protected_locked(old):
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    pass
            self._entries[key] = path
            self._entries.move_to_end(key)
            self._evict_locked()
            return path

    def _evict_locked(self) -> int:
        evicted = 0
        if len(self._entries) <= self._max_entries:
            return 0
        for candidate_key in list(self._entries.keys()):
            if len(self._entries) <= self._max_entries:
                break
            path = self._entries[candidate_key]
            if self._is_protected_locked(path):
                continue
            self._entries.pop(candidate_key, None)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            evicted += 1
        return evicted

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._entries.keys())

    def cancel_inflight(self) -> None:
        with self._lock:
            cancels = list(self._active_cancels)
            if self._inflight_cancel is not None:
                cancels.append(self._inflight_cancel)
            self._inflight_key = None
            self._inflight_cancel = None
            self._inflight_callbacks.clear()
        for ev in cancels:
            ev.set()

    def prefetch_async(
        self,
        key: str,
        url: str,
        ext: str,
        download_fn: Callable[..., Path],
        *,
        on_ready: Callable[[str, Path], None] | None = None,
    ) -> None:
        """Background-download `url` into the 5-track LRU cache unless already cached or in flight."""
        if not key or not url or not url.startswith(("http://", "https://")):
            return
        existing = self.get(key)
        if existing is not None:
            if on_ready is not None:
                on_ready(key, existing)
            return

        cancel_prev: threading.Event | None = None
        with self._lock:
            if self._closed:
                return
            if self._inflight_key == key and self._inflight_cancel is not None and not self._inflight_cancel.is_set():
                if on_ready is not None and on_ready not in self._inflight_callbacks:
                    self._inflight_callbacks.append(on_ready)
                return
            cancel_prev = self._inflight_cancel
            my_cancel = threading.Event()
            self._inflight_key = key
            self._inflight_cancel = my_cancel
            self._active_cancels.add(my_cancel)
            self._inflight_callbacks = [on_ready] if on_ready is not None else []

        if cancel_prev is not None:
            cancel_prev.set()

        self._dir.mkdir(parents=True, exist_ok=True)
        dest_path = self._dir / self._safe_filename(key, ext)

        def _worker() -> None:
            try:
                try:
                    out_path = download_fn(url, dest_path, cancel_event=my_cancel)
                except Exception:
                    try:
                        dest_path.unlink(missing_ok=True)
                        dest_path.with_name(dest_path.name + ".part").unlink(missing_ok=True)
                    except OSError:
                        pass
                    with self._lock:
                        if self._inflight_cancel is my_cancel:
                            self._inflight_key = None
                            self._inflight_cancel = None
                            self._inflight_callbacks.clear()
                    return

                if my_cancel.is_set() or not out_path.is_file() or out_path.stat().st_size <= 0:
                    try:
                        out_path.unlink(missing_ok=True)
                        dest_path.with_name(dest_path.name + ".part").unlink(missing_ok=True)
                    except OSError:
                        pass
                    return

                callbacks: list[Callable[[str, Path], None]] = []
                with self._lock:
                    if self._closed:
                        try:
                            out_path.unlink(missing_ok=True)
                            dest_path.with_name(dest_path.name + ".part").unlink(missing_ok=True)
                        except OSError:
                            pass
                        return
                    self._entries[key] = out_path
                    self._entries.move_to_end(key)
                    self._evict_locked()
                    if self._inflight_cancel is my_cancel:
                        callbacks = list(self._inflight_callbacks)
                        self._inflight_key = None
                        self._inflight_cancel = None
                        self._inflight_callbacks.clear()

                for cb in callbacks:
                    try:
                        cb(key, out_path)
                    except Exception:
                        pass
            finally:
                with self._lock:
                    self._active_cancels.discard(my_cancel)
                    self._threads.discard(threading.current_thread())

        t = threading.Thread(target=_worker, name="PreviewPrefetch", daemon=True)
        with self._lock:
            if self._closed:
                my_cancel.set()
                self._active_cancels.discard(my_cancel)
                return
            self._threads.add(t)
        t.start()

    def trim(self, *, keep_keys: set[str] | None = None) -> int:
        """Remove cached preview files not in `keep_keys` (skips any currently protected playing file)."""
        keep = keep_keys or set()
        removed = 0
        with self._lock:
            for key in list(self._entries.keys()):
                if key in keep:
                    continue
                path = self._entries[key]
                if self._is_protected_locked(path):
                    continue
                self._entries.pop(key, None)
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        return removed

    def clear(self, *, close: bool = False, join_timeout: float = 1.5) -> int:
        """Cancel and join in-flight prefetch threads, delete cached/part files, and remove empty cache dir on close."""
        with self._lock:
            if close:
                self._closed = True
        self.cancel_inflight()

        cur_thread = threading.current_thread()
        with self._lock:
            pending_threads = [t for t in self._threads if t is not cur_thread and t.is_alive()]
        for t in pending_threads:
            t.join(timeout=max(0.0, float(join_timeout)))

        removed = 0
        with self._lock:
            self._protected_paths.clear()
            for key in list(self._entries.keys()):
                path = self._entries.pop(key)
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        self._cleanup_orphan_files()
        if close and self._dir.is_dir():
            try:
                self._dir.rmdir()
            except OSError:
                pass
        return removed
