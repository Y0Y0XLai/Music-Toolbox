"""End-to-end orchestration pipeline for GD download and local audio completion."""

from __future__ import annotations

import inspect
import os
import re
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Sequence

from .audio_probe import parse_filename_query, read_local_audio_info
from .config import CACHE_RATE_LIMIT_NAME, get_cache_path
from .duplicate_guard import build_local_search_query
from .formatting import SpeedTracker
from .gd_client import DownloadCancelledError, GDClient, GDServiceUnavailableError
from .io_utils import atomic_write_text
from .lyrics_service import fetch_best_lyrics
from .matcher import (
    is_same_song,
    score_gd_candidate,
    select_best_audio_candidate,
    source_quality_priority,
    strip_benign_edition,
)
from .models import (
    GD_VALID_BRS,
    AppSettings,
    BatchItem,
    CoverArt,
    FileConflictPolicy,
    GDQueueItem,
    GDTrack,
    LyricResult,
    LyricsStyle,
    TrackBundle,
    gd_quality_label,
)
from .tagger import embed_all_metadata, extract_embedded_cover, sanitize_filename

SUPPORTED_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".wav", ".ogg", ".opus"}

DEFAULT_FILENAME_TEMPLATE = "{title}"

FILENAME_TEMPLATE_PRESETS: tuple[tuple[str, str], ...] = (
    ("{title}", "歌名"),
    ("{artist} - {title}", "歌手 - 歌名"),
    ("{title} - {artist}", "歌名 - 歌手"),
    ("{artist}/{album}/{title}", "歌手 / 專輯 / 歌名"),
    ("{artist}/{album}/{track} - {title}", "歌手 / 專輯 / 曲號 - 歌名"),
)

_LEADING_DIGITS_RE = re.compile(r"^\s*(\d+)")


def _format_track_token(raw_track: str) -> str:
    m = _LEADING_DIGITS_RE.match(raw_track or "")
    if m:
        return f"{int(m.group(1)):02d}"
    return (raw_track or "").strip()


def format_output_relative_path(
    template: str,
    *,
    title: str,
    artist: str,
    album: str = "",
    track_number: str = "",
    year: str = "",
    ext: str = ".flac",
    fallback_stem: str = "output",
) -> Path:
    """Render a safe relative output path (supporting `/` folders) from metadata and template tokens."""
    tmpl = (template or "").strip() or DEFAULT_FILENAME_TEMPLATE
    replacements = {
        "artist": artist.strip(),
        "title": title.strip(),
        "album": album.strip(),
        "track": _format_track_token(track_number),
        "year": year.strip(),
    }

    raw_parts = tmpl.replace("\\", "/").split("/")
    clean_parts: list[str] = []
    for raw_part in raw_parts:
        rendered = raw_part
        for key, val in replacements.items():
            rendered = rendered.replace("{" + key + "}", val)
        # Strip dangling separators left when leading/trailing tokens are empty (e.g. " - Song")
        rendered = re.sub(r"\s*[-–—]\s*$", "", rendered)
        rendered = re.sub(r"^\s*[-–—]\s*", "", rendered)
        rendered = rendered.strip(" .")
        if not rendered or rendered in (".", ".."):
            continue
        clean_parts.append(sanitize_filename(rendered))

    if not clean_parts:
        clean_parts = [sanitize_filename(title.strip() or fallback_stem or "output")]

    clean_parts[-1] = f"{clean_parts[-1]}{ext}"
    return Path(*clean_parts)


def write_sidecar_lrc(audio_path: Path, lyrics: str) -> Path | None:
    """Atomically write a UTF-8 `.lrc` sidecar file next to `audio_path` when `lyrics` is non-empty."""
    content = (lyrics or "").strip()
    if not content:
        return None
    lrc_path = audio_path.with_suffix(".lrc")
    return atomic_write_text(
        lrc_path,
        content + "\n",
        prefix=".mtb_lrc_",
        suffix=".lrc",
        fsync=False,
    )


class OutputSkippedError(Exception):
    """Raised when an export destination already exists and conflict policy is SKIP."""

    def __init__(self, existing_path: Path) -> None:
        self.existing_path = existing_path
        super().__init__(f"已跳過已存在檔案：{existing_path.name}")


def resolve_output_conflict(
    dest_path: Path,
    policy: FileConflictPolicy,
    used_dests: set[Path] | None = None,
) -> tuple[Path | None, bool]:
    """Apply `policy` to a target output path; returns `(resolved_path, skipped)`."""
    if policy == FileConflictPolicy.SKIP:
        if dest_path.exists() or (used_dests is not None and dest_path in used_dests):
            return None, True
        if used_dests is not None:
            used_dests.add(dest_path)
        return dest_path, False

    if policy == FileConflictPolicy.RENAME:
        candidate = dest_path
        idx = 2
        while candidate.exists() or (used_dests is not None and candidate in used_dests):
            candidate = dest_path.parent / f"{dest_path.stem} ({idx}){dest_path.suffix}"
            idx += 1
        if used_dests is not None:
            used_dests.add(candidate)
        return candidate, False

    # OVERWRITE: overwrite existing disk files, while avoiding intra-batch self-collision.
    candidate = dest_path
    if used_dests is not None:
        idx = 2
        while candidate in used_dests:
            candidate = dest_path.parent / f"{dest_path.stem} ({idx}){dest_path.suffix}"
            idx += 1
        used_dests.add(candidate)
    return candidate, False


def scan_audio_folder(folder: Path, recursive: bool = False) -> list[Path]:
    """Return sorted supported audio file paths inside `folder`."""
    if not folder.is_dir():
        return []
    iterator = folder.rglob("*") if recursive else folder.iterdir()
    files = [
        p
        for p in iterator
        if p.is_file() and p.suffix.lower() in SUPPORTED_AUDIO_EXTS
    ]
    return sorted(files, key=lambda p: str(p).lower())


class MusicPipeline:
    """Coordinates GD search, same-song quality resolution, LDDC verbatim lyrics, and atomic embedding."""

    def __init__(
        self,
        settings: AppSettings | None = None,
        gd_client: GDClient | None = None,
    ) -> None:
        self.settings = settings or AppSettings()
        self.gd_client = gd_client or GDClient(
            min_interval_sec=self.settings.gd_min_interval_sec,
            rate_limit_state_path=get_cache_path(CACHE_RATE_LIMIT_NAME),
        )
        self._bundle_cache_lock = threading.Lock()
        self._bundle_cache: OrderedDict[tuple[object, ...], tuple[float, TrackBundle]] = OrderedDict()
        self._bundle_cache_ttl_sec = 900.0
        self._bundle_cache_max = 16

    def trim_memory_caches(self, *, keep_bundle: TrackBundle | None = None) -> int:
        """Drop cached TrackBundles (which retain multi-MB cover bytes) during tray deep sleep."""
        dropped = 0
        with self._bundle_cache_lock:
            for key in list(self._bundle_cache.keys()):
                _, bundle = self._bundle_cache[key]
                if keep_bundle is not None and bundle is keep_bundle:
                    continue
                self._bundle_cache.pop(key, None)
                dropped += 1
        return dropped

    def invalidate_bundle_cache(self, *, source: str | None = None, track_id: str | None = None) -> None:
        """Clear cached resolved TrackBundles (all entries, or one track when source & track_id are given)."""
        with self._bundle_cache_lock:
            if source is None or track_id is None:
                self._bundle_cache.clear()
                return
            for key in list(self._bundle_cache.keys()):
                if len(key) >= 5 and key[3] == source and key[4] == track_id:
                    self._bundle_cache.pop(key, None)

    def _bundle_cache_get(self, key: tuple[object, ...]) -> TrackBundle | None:
        now = time.monotonic()
        with self._bundle_cache_lock:
            entry = self._bundle_cache.get(key)
            if entry is None:
                return None
            exp, bundle = entry
            if now > exp:
                self._bundle_cache.pop(key, None)
                return None
            self._bundle_cache.move_to_end(key)
            return bundle

    def _bundle_cache_set(self, key: tuple[object, ...], bundle: TrackBundle) -> None:
        now = time.monotonic()
        with self._bundle_cache_lock:
            self._bundle_cache[key] = (now + self._bundle_cache_ttl_sec, bundle)
            self._bundle_cache.move_to_end(key)
            while len(self._bundle_cache) > self._bundle_cache_max:
                self._bundle_cache.popitem(last=False)

    def update_settings(self, settings: AppSettings) -> None:
        self.settings = settings
        self.gd_client.set_min_interval(settings.gd_min_interval_sec)

    def close(self) -> None:
        self.gd_client.close()

    def resolve_search_sources(
        self,
        source_mode: str = "auto",
    ) -> list[str]:
        """Expand a toolbar/settings source mode into an ordered list of GD API source IDs."""
        mode = str(source_mode or "auto").strip().lower()
        if mode in ("joox", "netease"):
            return [mode]
        return list(self.gd_client.SUPPORTED_SOURCES)

    def search_gd(
        self,
        keyword: str,
        source_mode: str = "auto",
        expected_artist: str | None = None,
        expected_title: str | None = None,
        *,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Search GD Studio public API across default or single source and rank matches."""
        sources = self.resolve_search_sources(source_mode)
        if len(sources) > 1:
            if tuple(sources) == tuple(self.gd_client.SUPPORTED_SOURCES):
                return self.gd_client.search_both(
                    keyword,
                    count=8,
                    expected_artist=expected_artist,
                    expected_title=expected_title,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
            return self.gd_client.search_sources(
                keyword,
                sources,
                count=8,
                expected_artist=expected_artist,
                expected_title=expected_title,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )

        self.gd_client.last_partial_failures = []
        tracks = self.gd_client.search(
            keyword,
            source=sources[0],
            count=10,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )
        for track in tracks:
            score, penalized = score_gd_candidate(
                keyword,
                track,
                expected_artist=expected_artist,
                expected_title=expected_title,
            )
            track.match_score = score
            track.is_variant_penalized = penalized
        tracks.sort(key=lambda t: (-t.match_score, 1 if t.is_variant_penalized else 0))
        return tracks

    def _bundle_cache_key(
        self,
        cfg: AppSettings,
        eff_probe: str,
        selected: GDTrack,
    ) -> tuple[object, ...]:
        return (
            cfg.gd_audio_br,
            cfg.effective_strict_24bit,
            eff_probe,
            selected.source,
            selected.id,
            cfg.lyrics_style.value,
            cfg.lrc_ms_digits,
            cfg.include_translation_lyrics,
        )

    def update_cached_bundle(
        self,
        anchor_track: GDTrack,
        bundle: TrackBundle,
        *,
        probe_mode: str | None = None,
    ) -> None:
        """Refresh the 15-minute bundle cache after background progressive probing upgrades quality."""
        best = bundle.selected_track
        if not best.audio_url or best.quality is None:
            return
        cfg = replace(self.settings)
        if cfg.effective_strict_24bit and not best.quality.is_24bit_lossless:
            return
        eff_probe = str(probe_mode if probe_mode is not None else cfg.gd_probe_mode).strip().lower()
        if eff_probe not in ("smart", "all", "selected_only"):
            eff_probe = "smart"
        self._bundle_cache_set(self._bundle_cache_key(cfg, eff_probe, anchor_track), bundle)
        if (best.source, best.id) != (anchor_track.source, anchor_track.id):
            self._bundle_cache_set(self._bundle_cache_key(cfg, eff_probe, best), bundle)

    def _safe_probe_track(
        self,
        target: GDTrack,
        *,
        br: int,
        allow_downgrade: bool = True,
        reserve_slots: int = 0,
        max_rate_limit_retries: int | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> tuple[GDTrack, bool]:
        """Probe one track safely, propagating cancellation and reporting whether a transient error occurred."""
        import httpx

        probe_fn = self.gd_client.probe_track_audio
        is_native = getattr(probe_fn, "__func__", None) is GDClient.probe_track_audio
        kwargs: dict[str, Any] = {
            "br": br,
            "cancel_event": cancel_event,
            "wait_cb": wait_cb,
        }
        if is_native:
            if not allow_downgrade:
                kwargs["allow_downgrade"] = False
            if reserve_slots > 0:
                kwargs["reserve_slots"] = reserve_slots
            if max_rate_limit_retries is not None:
                kwargs["max_rate_limit_retries"] = max_rate_limit_retries

        try:
            probed = probe_fn(target, **kwargs)
            had_transient = (
                bool(self.gd_client.last_probe_had_transient_error())
                if hasattr(self.gd_client, "last_probe_had_transient_error")
                else False
            )
            return probed, had_transient
        except DownloadCancelledError:
            raise
        except (httpx.HTTPError, GDServiceUnavailableError):
            return replace(target, audio_url="", quality=None), True
        except ValueError:
            return replace(target, audio_url="", quality=None), False

    def refresh_track_audio_for_preview(
        self,
        track: GDTrack,
        *,
        br: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> GDTrack:
        """Re-fetch a fresh stream URL (and track metadata if needed) on the exact same source after idle expiry."""
        target_br = int(br) if br is not None else self.settings.gd_audio_br
        allow_downgrade = not self.settings.effective_strict_24bit

        if hasattr(self.gd_client, "clear_retry_cooldowns"):
            self.gd_client.clear_retry_cooldowns()
        if hasattr(self.gd_client, "invalidate_track_audio_cache"):
            self.gd_client.invalidate_track_audio_cache(track.source, track.id)
        self.invalidate_bundle_cache(source=track.source, track_id=track.id)

        # 1. Fast path: re-request fresh signed URL for the exact same source + track ID
        probed, had_transient = self._safe_probe_track(
            track,
            br=target_br,
            allow_downgrade=allow_downgrade,
            cancel_event=cancel_event,
        )
        if probed.audio_url and probed.quality is not None:
            return probed

        # 2. Fallback: re-search the same source in case the track ID or source metadata changed after long idle
        query = f"{track.artist_str} {track.name}".strip() or track.name.strip()
        if query and track.source and not had_transient:
            search_fn = getattr(self.gd_client, "search_sources", None)
            if callable(search_fn):
                search_kwargs: dict[str, Any] = {
                    "count": 8,
                    "expected_artist": track.artist_str or None,
                    "expected_title": track.name or None,
                    "cancel_event": cancel_event,
                }
                if getattr(search_fn, "__func__", None) is GDClient.search_sources:
                    search_kwargs["bypass_cache"] = True
                try:
                    refreshed_cands = search_fn(query, [track.source], **search_kwargs)
                except DownloadCancelledError:
                    raise
                except Exception:
                    refreshed_cands = []
                    had_transient = True

                tried_ids = {track.id}
                same_song_hits = [
                    c for c in refreshed_cands
                    if c.source == track.source and c.id not in tried_ids and is_same_song(track, c)
                ]
                for cand in same_song_hits[:2]:
                    tried_ids.add(cand.id)
                    cand_probed, cand_transient = self._safe_probe_track(
                        cand,
                        br=target_br,
                        allow_downgrade=allow_downgrade,
                        cancel_event=cancel_event,
                    )
                    had_transient = had_transient or cand_transient
                    if cand_probed.audio_url and cand_probed.quality is not None:
                        return cand_probed

        gd_state, gd_reason = (
            self.gd_client.get_service_health()
            if hasattr(self.gd_client, "get_service_health")
            else ("ok", "")
        )
        if gd_state == "offline" or had_transient:
            suffix = f"（{gd_reason}）" if gd_reason else ""
            raise GDServiceUnavailableError(
                f"重新取得 {track.source_label} 試聽串流失敗，GD API 暫時無法連線{suffix}",
                source=track.source,
                reason=gd_reason or "服務暫時中斷",
                host_wide=(gd_state == "offline"),
            )
        raise RuntimeError(f"無法從 {track.source_label} 重新取得試聽串流，請稍後重試或切換其他音源")

    @staticmethod
    def _collect_same_song_probe_targets(
        selected: GDTrack,
        all_candidates: Sequence[GDTrack],
        *,
        exclude_keys: set[tuple[str, str]] | None = None,
        max_per_source: int = 2,
    ) -> list[GDTrack]:
        """Collect same-song counterparts (cross-source first, then alternate editions on same source)."""
        excluded = set(exclude_keys) if exclude_keys is not None else set()
        excluded.add((selected.source, selected.id))

        by_source: dict[str, list[GDTrack]] = {}
        seen_keys: set[tuple[str, str]] = set(excluded)
        for cand in all_candidates:
            key = (cand.source, cand.id)
            if key in seen_keys:
                continue
            if not is_same_song(selected, cand):
                continue
            seen_keys.add(key)
            by_source.setdefault(cand.source, []).append(cand)

        if not by_source:
            return []

        cap = max(1, int(max_per_source))
        for src, items in by_source.items():
            items.sort(key=lambda t: (1 if t.is_variant_penalized else 0, -t.match_score))
            by_source[src] = items[:cap]

        # Prioritize counterpart sources (ordered by hi-res priority) ahead of alternate releases on selected.source
        other_sources = sorted(
            (s for s in by_source if s != selected.source),
            key=lambda s: (-source_quality_priority(s), s),
        )
        source_order = other_sources + ([selected.source] if selected.source in by_source else [])

        ordered: list[GDTrack] = []
        for depth in range(cap):
            for src in source_order:
                bucket = by_source[src]
                if depth < len(bucket):
                    ordered.append(bucket[depth])
        return ordered

    def _missing_rescue_sources(
        self,
        selected: GDTrack,
        all_candidates: Sequence[GDTrack],
    ) -> list[str]:
        """Return configured counterpart sources absent from same-song candidates (e.g. album tracklists)."""
        configured = self.resolve_search_sources(self.settings.gd_source_mode)
        present = {selected.source}
        for cand in all_candidates:
            if cand.source in present:
                continue
            if is_same_song(selected, cand):
                present.add(cand.source)
        missing = [s for s in configured if s not in present]
        missing.sort(key=lambda s: (-source_quality_priority(s), s))
        return missing[:2]

    def _rescue_counterpart_sources(
        self,
        selected: GDTrack,
        existing_candidates: Sequence[GDTrack],
        *,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        reserve_slots: int = 0,
        max_rate_limit_retries: int | None = None,
        skip_cooled_sources: bool = False,
    ) -> tuple[list[GDTrack], bool]:
        """Actively search missing counterpart source(s) by 'artist title' when candidate pool is single-sourced."""
        import httpx

        missing = self._missing_rescue_sources(selected, existing_candidates)
        if not missing:
            return [], False
        core_title = strip_benign_edition(selected.name) or selected.name.strip()
        if not core_title:
            return [], False
        primary_artist = selected.artists[0].strip() if selected.artists else ""
        query = f"{primary_artist} {core_title}".strip()

        rescued: list[GDTrack] = []
        seen_keys: set[tuple[str, str]] = {(c.source, c.id) for c in existing_candidates}
        seen_keys.add((selected.source, selected.id))
        had_transient = False

        search_fn = self.gd_client.search
        is_native = getattr(search_fn, "__func__", None) is GDClient.search

        for src in missing:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            if (
                skip_cooled_sources
                and hasattr(self.gd_client, "_is_source_cooled_down")
                and self.gd_client._is_source_cooled_down(src)
            ):
                continue
            search_kwargs: dict[str, Any] = {
                "source": src,
                "count": 6,
                "page": 1,
                "cancel_event": cancel_event,
                "wait_cb": wait_cb,
            }
            if is_native:
                if reserve_slots > 0:
                    search_kwargs["reserve_slots"] = reserve_slots
                if max_rate_limit_retries is not None:
                    search_kwargs["max_rate_limit_retries"] = max_rate_limit_retries
            try:
                hits = search_fn(query, **search_kwargs)
            except DownloadCancelledError:
                raise
            except (httpx.HTTPError, GDServiceUnavailableError):
                had_transient = True
                if reserve_slots > 0:
                    break
                continue
            except Exception:
                continue

            matched: list[GDTrack] = []
            for cand in hits:
                key = (cand.source, cand.id)
                if key in seen_keys:
                    continue
                if not is_same_song(selected, cand):
                    continue
                score, penalized = score_gd_candidate(
                    query,
                    cand,
                    expected_artist=primary_artist or None,
                    expected_title=core_title,
                )
                cand.match_score = score
                cand.is_variant_penalized = penalized
                if penalized and not selected.is_variant_penalized:
                    continue
                seen_keys.add(key)
                matched.append(cand)
            matched.sort(key=lambda t: (1 if t.is_variant_penalized else 0, -t.match_score))
            rescued.extend(matched[:2])

        return rescued, had_transient

    def has_progressive_probe_work(
        self,
        bundle: TrackBundle,
        all_candidates: Sequence[GDTrack],
    ) -> bool:
        """Fast in-memory check whether Layer-1 background progressive quality probing has work to do."""
        if bundle.local_audio_path is not None:
            return False
        cfg = self.settings
        mode = str(cfg.gd_probe_mode or "smart").strip().lower()
        if mode == "selected_only":
            return False
        br = cfg.gd_audio_br if cfg.gd_audio_br in GD_VALID_BRS else 999
        if br != 999 and mode != "all":
            return False

        anchor = bundle.selected_track
        probed_keys = {(c.source, c.id) for c in bundle.probed_counterparts}
        probed_keys.add((anchor.source, anchor.id))
        if self._collect_same_song_probe_targets(anchor, all_candidates, exclude_keys=probed_keys, max_per_source=2):
            return True
        if br == 999 and self._missing_rescue_sources(anchor, all_candidates):
            return True
        return False

    def probe_same_song_progressive(
        self,
        bundle: TrackBundle,
        all_candidates: Sequence[GDTrack],
        *,
        item_cb: Callable[[int, Any], None] | None = None,
        cancel_event: threading.Event | None = None,
        reserve_slots: int = 3,
    ) -> tuple[list[GDTrack], bool]:
        """Layer-1 background progressive probe for same-song editions & cross-source rescue under quota reserve."""
        if bundle.local_audio_path is not None:
            return [], False
        cfg = replace(self.settings)
        mode = str(cfg.gd_probe_mode or "smart").strip().lower()
        if mode == "selected_only":
            return [], False
        br = cfg.gd_audio_br if cfg.gd_audio_br in GD_VALID_BRS else 999
        if br != 999 and mode != "all":
            return [], False

        anchor = bundle.selected_track
        probed_keys = {(c.source, c.id) for c in bundle.probed_counterparts}
        probed_keys.add((anchor.source, anchor.id))
        newly_probed: list[GDTrack] = []
        had_transient = False
        emit_idx = 0

        # Step 1: Probe remaining same-song candidates in current list (cross-source + alternate releases on same source)
        targets = self._collect_same_song_probe_targets(
            anchor,
            all_candidates,
            exclude_keys=probed_keys,
            max_per_source=2,
        )
        for cand in targets:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            probed, transient = self._safe_probe_track(
                cand,
                br=br,
                allow_downgrade=False,
                reserve_slots=reserve_slots,
                max_rate_limit_retries=1,
                cancel_event=cancel_event,
            )
            if transient:
                had_transient = True
                break
            probed_keys.add((probed.source, probed.id))
            if not probed.audio_url or is_same_song(anchor, probed):
                newly_probed.append(probed)
                if item_cb is not None:
                    item_cb(emit_idx, (probed, False))
                    emit_idx += 1

        # Step 2 (P1): Cross-source rescue when candidate pool lacks a configured counterpart source (e.g. albums)
        if not had_transient and br == 999:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            rescued_cands, rescue_transient = self._rescue_counterpart_sources(
                anchor,
                all_candidates,
                cancel_event=cancel_event,
                reserve_slots=reserve_slots,
                max_rate_limit_retries=1,
                skip_cooled_sources=True,
            )
            if rescue_transient:
                had_transient = True
            for rc in rescued_cands:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("已取消")
                if (rc.source, rc.id) in probed_keys:
                    continue
                probed, transient = self._safe_probe_track(
                    rc,
                    br=br,
                    allow_downgrade=False,
                    reserve_slots=reserve_slots,
                    max_rate_limit_retries=1,
                    cancel_event=cancel_event,
                )
                if transient:
                    had_transient = True
                    break
                probed_keys.add((probed.source, probed.id))
                if probed.audio_url and probed.quality is not None and is_same_song(anchor, probed):
                    newly_probed.append(probed)
                    if item_cb is not None:
                        item_cb(emit_idx, (probed, True))
                        emit_idx += 1

        return newly_probed, had_transient

    def resolve_best_version(
        self,
        selected: GDTrack,
        all_candidates: list[GDTrack],
        strict_24bit: bool,
        *,
        target_br: int | None = None,
        probe_mode: str | None = None,
        allow_cross_source_rescue: bool | None = None,
        out_meta: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> tuple[GDTrack, list[GDTrack], str]:
        """Probe selected track and counterparts (including same-source editions and optional cross-source rescue)."""
        br = target_br if target_br in GD_VALID_BRS else (
            self.settings.gd_audio_br if self.settings.gd_audio_br in GD_VALID_BRS else 999
        )
        effective_strict = bool(strict_24bit and br == 999)
        raw_mode = str(probe_mode if probe_mode is not None else self.settings.gd_probe_mode).strip().lower()
        mode = raw_mode if raw_mode in ("smart", "all", "selected_only") else "smart"
        allow_downgrade = not effective_strict
        had_transient = False
        rescued_tracks: list[GDTrack] = []

        probed_selected, sel_transient = self._safe_probe_track(
            selected,
            br=br,
            allow_downgrade=allow_downgrade,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )
        had_transient = had_transient or sel_transient
        probed_list: list[GDTrack] = [probed_selected]
        probed_keys: set[tuple[str, str]] = {(selected.source, selected.id)}

        configured_sources = self.resolve_search_sources(self.settings.gd_source_mode)
        source_mismatch = bool(configured_sources and selected.source not in configured_sources)
        selected_hit = bool(
            not source_mismatch
            and probed_selected.audio_url
            and probed_selected.quality is not None
            and probed_selected.quality.downgraded_from_br is None
            and (not effective_strict or probed_selected.quality.is_24bit_lossless)
        )
        force_queue_rescue = bool(
            allow_cross_source_rescue
            and mode != "selected_only"
            and (source_mismatch or (br == 999 and not (probed_selected.quality and probed_selected.quality.is_24bit_lossless)))
            and self._missing_rescue_sources(selected, all_candidates)
        )
        should_probe_counterparts = (mode == "all") or (mode == "smart" and not selected_hit) or force_queue_rescue

        def _has_verified_24bit() -> bool:
            return any(
                c.audio_url and c.quality is not None and c.quality.is_24bit_lossless
                for c in probed_list
            )

        def _has_clean_target_hit() -> bool:
            return any(
                c.audio_url
                and c.quality is not None
                and c.quality.downgraded_from_br is None
                and (not effective_strict or c.quality.is_24bit_lossless)
                for c in probed_list
            )

        if should_probe_counterparts:
            targets = self._collect_same_song_probe_targets(
                selected,
                all_candidates,
                exclude_keys=probed_keys,
                max_per_source=2,
            )
            for cand in targets:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("已取消")
                probed_cand, cand_transient = self._safe_probe_track(
                    cand,
                    br=br,
                    allow_downgrade=allow_downgrade,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
                had_transient = had_transient or cand_transient
                probed_keys.add((cand.source, cand.id))
                if probed_cand.audio_url and is_same_song(probed_selected, probed_cand):
                    probed_list.append(probed_cand)
                    if mode == "smart":
                        if effective_strict and _has_verified_24bit():
                            break
                        if not effective_strict and _has_clean_target_hit():
                            break

            do_rescue = (
                (mode != "selected_only" and (source_mismatch or (br == 999 and (effective_strict or mode == "all"))))
                if allow_cross_source_rescue is None
                else bool(allow_cross_source_rescue and mode != "selected_only" and (source_mismatch or br == 999))
            )
            if do_rescue and (mode == "all" or source_mismatch or not _has_verified_24bit()):
                rescued_cands, rescue_transient = self._rescue_counterpart_sources(
                    selected,
                    all_candidates,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
                had_transient = had_transient or rescue_transient
                for rc in rescued_cands:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消")
                    if (rc.source, rc.id) in probed_keys:
                        continue
                    probed_rc, rc_transient = self._safe_probe_track(
                        rc,
                        br=br,
                        allow_downgrade=allow_downgrade,
                        cancel_event=cancel_event,
                        wait_cb=wait_cb,
                    )
                    had_transient = had_transient or rc_transient
                    probed_keys.add((rc.source, rc.id))
                    if probed_rc.audio_url and is_same_song(probed_selected, probed_rc):
                        probed_list.append(probed_rc)
                        rescued_tracks.append(probed_rc)
                        if mode == "smart" and effective_strict and _has_verified_24bit():
                            break

        if out_meta is not None:
            out_meta["had_transient_error"] = had_transient
            out_meta["rescued_tracks"] = rescued_tracks

        best = select_best_audio_candidate(probed_list, strict_24bit=effective_strict)
        if best is None:
            gd_state, gd_reason = self.gd_client.get_service_health()
            if gd_state == "offline":
                suffix = f"（{gd_reason}）" if gd_reason else ""
                note = f"GD API 暫時無法連線{suffix}"
            elif effective_strict:
                note = "僅限 24-bit 無損已啟用：此曲目前未取得驗證 24-bit FLAC 音源"
            else:
                note = "未取得可播放音訊連結"
            return probed_selected, probed_list, note

        q_label = best.quality.quality_label() if best.quality else "未知音質"
        if best.source != selected.source or best.id != selected.id:
            if not probed_selected.audio_url or probed_selected.quality is None:
                note = f"原音源 {selected.source_label} 無法取得串流，已自動改選 {best.source_label}（{q_label}）"
            else:
                note = f"已自動改選 {best.source_label} 同曲更高音質（{q_label}）"
        elif best.quality is not None and best.quality.downgraded_from_br is not None:
            orig_lbl = gd_quality_label(best.quality.downgraded_from_br, short=True)
            note = f"{best.source_label} 目標音質（{orig_lbl}）無可用檔案，已自動降階為 {q_label}"
        elif br == 999:
            note = f"已確認 {best.source_label} 最高音質（{q_label}）"
        else:
            note = f"已確認 {best.source_label} 音質（{q_label}）"
        return best, probed_list, note

    def _gd_lyric_fallback_factory(
        self,
        primary: GDTrack,
        secondary: GDTrack | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ):
        def _fallback() -> str:
            txt = self.gd_client.get_original_lyric(
                primary.source,
                primary.lyric_id,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
            if not txt and secondary is not None and (
                secondary.source != primary.source or secondary.id != primary.id
            ):
                txt = self.gd_client.get_original_lyric(
                    secondary.source,
                    secondary.lyric_id,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
            return txt

        return _fallback

    def prepare_gd_bundle(
        self,
        selected: GDTrack,
        all_candidates: list[GDTrack],
        status_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        force_refresh: bool = False,
        probe_mode: str | None = None,
        cross_source_rescue: bool | None = None,
    ) -> TrackBundle:
        """Resolve best GD audio version, high-res cover, and LDDC verbatim original lyrics with 15m caching."""
        cfg = replace(self.settings)
        eff_probe = str(probe_mode if probe_mode is not None else cfg.gd_probe_mode).strip().lower()
        if eff_probe not in ("smart", "all", "selected_only"):
            eff_probe = "smart"
        bundle_key = self._bundle_cache_key(cfg, eff_probe, selected)
        if not force_refresh:
            cached_bundle = self._bundle_cache_get(bundle_key)
            if cached_bundle is not None:
                return replace(cached_bundle)

        if status_cb:
            status_cb("正在探測音質與串流...")
        resolve_meta: dict[str, Any] = {}
        best_track, counterparts, note = self.resolve_best_version(
            selected,
            all_candidates,
            strict_24bit=cfg.effective_strict_24bit,
            target_br=cfg.gd_audio_br,
            probe_mode=eff_probe,
            allow_cross_source_rescue=cross_source_rescue,
            out_meta=resolve_meta,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )

        if cfg.lyrics_style == LyricsStyle.NONE:
            if status_cb:
                status_cb("正在取得封面...")
            cover_candidates = self.gd_client.fetch_cover_candidates(
                best_track,
                counterparts,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
            best_lyric, lyric_candidates = None, []
        else:
            if status_cb:
                status_cb("正在取得封面與逐字歌詞...")
            duration_sec = best_track.quality.duration_sec if best_track.quality else None
            gd_fallback = self._gd_lyric_fallback_factory(
                best_track,
                selected,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
            with ThreadPoolExecutor(max_workers=2) as pool:
                cov_fut = pool.submit(
                    self.gd_client.fetch_cover_candidates,
                    best_track,
                    counterparts,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
                lyr_fut = pool.submit(
                    fetch_best_lyrics,
                    title=best_track.name,
                    artists=best_track.artists,
                    album=best_track.album,
                    duration_sec=duration_sec,
                    style=cfg.lyrics_style,
                    ms_digits=cfg.lrc_ms_digits,
                    gd_fallback_fn=gd_fallback,
                    cancel_event=cancel_event,
                    include_translation=cfg.include_translation_lyrics,
                )
                cover_candidates = cov_fut.result()
                best_lyric, lyric_candidates = lyr_fut.result()
        cover = cover_candidates[0] if cover_candidates else None

        result = TrackBundle(
            selected_track=best_track,
            probed_counterparts=counterparts,
            cover=cover,
            cover_candidates=cover_candidates,
            lyrics=best_lyric,
            lyric_candidates=lyric_candidates,
            selection_note=note,
        )
        # Never lock transient probe failures or unmet strict-24bit results into the 15-minute cache
        cacheable = (
            bool(best_track.audio_url)
            and best_track.quality is not None
            and not resolve_meta.get("had_transient_error")
            and (not cfg.effective_strict_24bit or best_track.quality.is_24bit_lossless)
        )
        if cacheable:
            self._bundle_cache_set(bundle_key, result)
        return result

    def prepare_local_bundle(
        self,
        local_path: Path,
        selected: GDTrack,
        status_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        pre_read_info: tuple[Any, dict[str, str]] | None = None,
    ) -> TrackBundle:
        """Read local audio technical specs and fetch GD metadata/cover + LDDC verbatim lyrics concurrently."""
        cfg = replace(self.settings)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")
        if pre_read_info is not None:
            local_quality, existing_meta = pre_read_info
        else:
            if status_cb:
                status_cb("正在讀取本地音訊資訊...")
            local_quality, existing_meta = read_local_audio_info(local_path)

        if cfg.lyrics_style == LyricsStyle.NONE:
            if status_cb:
                status_cb("正在取得封面...")
            cover_candidates = self.gd_client.fetch_cover_candidates(
                selected,
                (),
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
            best_lyric, lyric_candidates = None, []
        else:
            if status_cb:
                status_cb("正在取得封面與逐字歌詞...")
            title = selected.name or existing_meta.get("title", "")
            artists = selected.artists or ([existing_meta["artist"]] if existing_meta.get("artist") else [])
            album = selected.album or existing_meta.get("album", "")
            gd_fallback = self._gd_lyric_fallback_factory(
                selected,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            )
            with ThreadPoolExecutor(max_workers=2) as pool:
                cov_fut = pool.submit(
                    self.gd_client.fetch_cover_candidates,
                    selected,
                    (),
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
                lyr_fut = pool.submit(
                    fetch_best_lyrics,
                    title=title,
                    artists=artists,
                    album=album,
                    duration_sec=local_quality.duration_sec,
                    style=cfg.lyrics_style,
                    ms_digits=cfg.lrc_ms_digits,
                    gd_fallback_fn=gd_fallback,
                    cancel_event=cancel_event,
                    include_translation=cfg.include_translation_lyrics,
                )
                cover_candidates = cov_fut.result()
                best_lyric, lyric_candidates = lyr_fut.result()
        embedded_cover = extract_embedded_cover(local_path)
        if embedded_cover is not None and all(c.data != embedded_cover.data for c in cover_candidates):
            cover_candidates.append(embedded_cover)
        cover = cover_candidates[0] if cover_candidates else None

        return TrackBundle(
            selected_track=selected,
            local_audio_path=local_path,
            local_quality=local_quality,
            cover=cover,
            cover_candidates=cover_candidates,
            lyrics=best_lyric,
            lyric_candidates=lyric_candidates,
            selection_note=f"本地音檔：{local_path.name}（{local_quality.quality_label()}）",
            original_meta=existing_meta,
        )

    def prepare_local_fallback_bundle(
        self,
        local_path: Path,
        *,
        title: str = "",
        artists: list[str] | None = None,
        album: str = "",
        reason: str = "",
        status_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TrackBundle:
        """Build an export-ready local TrackBundle using embedded metadata/cover and LDDC lyrics when GD is unavailable."""
        cfg = replace(self.settings)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")
        if status_cb:
            status_cb("正在讀取本地音訊資訊...")
        local_quality, existing_meta = read_local_audio_info(local_path)
        _, parsed_artist, parsed_title = parse_filename_query(local_path)

        eff_title = (title or "").strip() or existing_meta.get("title", "").strip() or (parsed_title or "").strip() or local_path.stem
        if artists:
            eff_artists = [a.strip() for a in artists if a.strip()]
        else:
            raw_art = existing_meta.get("artist", "").strip() or (parsed_artist or "").strip()
            eff_artists = [a.strip() for a in raw_art.split("/") if a.strip()] if raw_art else []
        eff_album = (album or "").strip() or existing_meta.get("album", "").strip()

        synthetic_track = GDTrack(
            id="",
            name=eff_title,
            artists=eff_artists,
            album=eff_album,
            pic_id="",
            lyric_id="",
            source="local",
        )
        cover_candidates = self.gd_client.fetch_cover_candidates(
            synthetic_track,
            (),
            cancel_event=cancel_event,
            allow_gd_fallback=False,
        )
        embedded_cover = extract_embedded_cover(local_path)
        if embedded_cover is not None and all(c.data != embedded_cover.data for c in cover_candidates):
            cover_candidates.append(embedded_cover)
        cover = cover_candidates[0] if cover_candidates else None

        if status_cb:
            status_cb("正在透過其他歌詞來源抓取逐字原文歌詞...")
        best_lyric, lyric_candidates = fetch_best_lyrics(
            title=eff_title,
            artists=eff_artists,
            album=eff_album,
            duration_sec=local_quality.duration_sec,
            style=cfg.lyrics_style,
            ms_digits=cfg.lrc_ms_digits,
            gd_fallback_fn=None,
            cancel_event=cancel_event,
            include_translation=cfg.include_translation_lyrics,
        )

        suffix = f"（{reason}，已自動從其他來源載入歌詞）" if reason else "（已從其他來源載入歌詞）"
        return TrackBundle(
            selected_track=synthetic_track,
            local_audio_path=local_path,
            local_quality=local_quality,
            cover=cover,
            cover_candidates=cover_candidates,
            lyrics=best_lyric,
            lyric_candidates=lyric_candidates,
            selection_note=f"本地音檔：{local_path.name}（{local_quality.quality_label()}）{suffix}",
            original_meta=existing_meta,
        )

    def prepare_local_file_auto(
        self,
        local_path: Path,
        status_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TrackBundle:
        """Auto-search GD prioritizing clean embedded tags, falling back to local+LDDC lyrics if GD is unavailable."""
        existing_meta: dict[str, str] = {}
        pre_info: tuple[Any, dict[str, str]] | None = None
        try:
            q_info, existing_meta = read_local_audio_info(local_path)
            pre_info = (q_info, existing_meta)
        except Exception:
            existing_meta = {}
        query, exp_artist, exp_title, _origin = build_local_search_query(
            local_path,
            existing_meta,
            parse_filename_query,
        )
        if not query:
            raise ValueError(f"無法從標籤或檔名辨識搜尋關鍵字: {local_path.name}")

        wait_cb = (
            (lambda sec: status_cb(f"GD API 達頻率限制，等待 {int(sec)} 秒後自動繼續..."))
            if status_cb
            else None
        )
        if status_cb:
            status_cb(f"正在搜尋 GD：{local_path.name}")
        try:
            src_mode = str(self.settings.gd_source_mode or "auto").strip().lower()
            if src_mode == "auto":
                cands = self.gd_client.search_fast_for_local(
                    query,
                    count=8,
                    expected_artist=exp_artist,
                    expected_title=exp_title,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
            else:
                cands = self.search_gd(
                    query,
                    source_mode=src_mode,
                    expected_artist=exp_artist,
                    expected_title=exp_title,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
        except GDServiceUnavailableError as exc:
            fallback = self.prepare_local_fallback_bundle(
                local_path,
                title=existing_meta.get("title", "") or (exp_title or ""),
                artists=[existing_meta["artist"]] if existing_meta.get("artist") else ([exp_artist] if exp_artist else []),
                album=existing_meta.get("album", ""),
                reason="GD 暫時離線",
                status_cb=status_cb,
                cancel_event=cancel_event,
            )
            if fallback.lyrics is not None or fallback.cover is not None:
                return fallback
            raise exc
        if not cands or cands[0].match_score < 45.0:
            raise ValueError(f"找不到足夠匹配的歌曲 ({local_path.name})")

        prep_local_kw: dict[str, Any] = {
            "status_cb": status_cb,
            "cancel_event": cancel_event,
            "wait_cb": wait_cb,
        }
        if pre_info is not None and getattr(self.prepare_local_bundle, "__func__", None) is MusicPipeline.prepare_local_bundle:
            prep_local_kw["pre_read_info"] = pre_info
        return self.prepare_local_bundle(
            local_path,
            cands[0],
            **prep_local_kw,
        )

    def prepare_local_file_with_query(
        self,
        local_path: Path,
        custom_query: str,
        *,
        status_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TrackBundle:
        """Manually search GD with a user-supplied query/artist-title string for a local audio file."""
        q_raw = custom_query.strip()
        if not q_raw:
            raise ValueError("請輸入搜尋關鍵字")

        exp_artist: str | None = None
        exp_title: str | None = q_raw
        search_kw = q_raw
        for sep in (" - ", " — ", " – "):
            if sep in q_raw:
                left, right = q_raw.split(sep, 1)
                if left.strip() and right.strip():
                    exp_artist = left.strip()
                    exp_title = right.strip()
                    search_kw = f"{exp_artist} {exp_title}"
                    break

        wait_cb = (
            (lambda sec: status_cb(f"GD API 達頻率限制，等待 {int(sec)} 秒後自動繼續..."))
            if status_cb
            else None
        )
        if status_cb:
            status_cb(f"正在手動搜尋 GD「{search_kw}」...")
        cands = self.search_gd(
            search_kw,
            source_mode=self.settings.gd_source_mode,
            expected_artist=exp_artist,
            expected_title=exp_title,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )
        if not cands or cands[0].match_score < 35.0:
            raise ValueError(f"找不到匹配「{q_raw}」的歌曲")

        return self.prepare_local_bundle(
            local_path,
            cands[0],
            status_cb=status_cb,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )

    def run_batch_retry_failed(
        self,
        items: list[BatchItem],
        *,
        status_cb: Callable[[str], None] | None = None,
        item_cb: Callable[[int, BatchItem], None] | None = None,
        progress_cb: Callable[[int, int | None], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, int]:
        """Re-run matching ONLY for failed BatchItems, leaving succeeded items untouched."""
        targets = [
            (idx, item)
            for idx, item in enumerate(items)
            if item.status.startswith("失敗") or bool(item.error)
        ]
        total = len(targets)
        ok = 0
        failed = 0

        for pos, (idx, item) in enumerate(targets):
            if cancel_event is not None and cancel_event.is_set():
                break
            item.bundle = None
            item.error = ""
            item.checked = True
            item.status = "重試匹配中..."
            if item_cb:
                item_cb(idx, item)

            try:
                bundle = self.prepare_local_file_auto(
                    item.audio_path,
                    status_cb=status_cb,
                    cancel_event=cancel_event,
                )
                self._populate_batch_item_from_bundle(item, bundle)
                ok += 1
            except DownloadCancelledError:
                item.status = "待處理"
                if item_cb:
                    item_cb(idx, item)
                break
            except Exception as exc:
                item.error = str(exc) or exc.__class__.__name__
                item.status = f"失敗：{item.error}"
                failed += 1

            if item_cb:
                item_cb(idx, item)
            if progress_cb:
                progress_cb(pos + 1, total)

        return ok, failed

    def run_gd_queue_export(
        self,
        queue_items: list[GDQueueItem],
        *,
        status_cb: Callable[[str], None] | None = None,
        item_cb: Callable[[int, GDQueueItem], None] | None = None,
        progress_cb: Callable[[int, int | None], None] | None = None,
        speed_cb: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        preserve_part_event: threading.Event | None = None,
        only_indices: set[int] | None = None,
        preview_cache_lookup: Callable[[GDTrack, int], Path | None] | None = None,
    ) -> tuple[int, int]:
        """Sequentially resolve hi-res streams, fetch lyrics, download, and embed each queued GD track."""
        allowed_ids: set[str] | None = (
            {queue_items[i].task_id for i in only_indices if 0 <= i < len(queue_items)}
            if only_indices is not None
            else None
        )
        processed_ids: set[str] = set()
        ok = 0
        failed = 0
        pos = -1
        consecutive_outages = 0
        tracker = SpeedTracker()
        active_prefixes = ("處理中", "下載中", "探測音質", "封面／歌詞封裝")

        def _wait_if_paused(active_idx: int | None = None, active_item: GDQueueItem | None = None) -> None:
            if pause_event is None or not pause_event.is_set():
                return
            prev_status = active_item.status if active_item is not None else ""
            if active_item is not None and active_idx is not None:
                active_item.status = "已暫停"
                active_item.speed_bps = 0.0
                if item_cb:
                    item_cb(active_idx, active_item)
            if speed_cb:
                speed_cb(0.0)
            if status_cb:
                status_cb("佇列下載已暫停")
            while pause_event.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("已取消")
                time.sleep(0.15)
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("已取消")
            if active_item is not None and active_idx is not None:
                active_item.status = prev_status or "處理中..."
                if item_cb:
                    item_cb(active_idx, active_item)

        def _next_target() -> tuple[int, GDQueueItem] | None:
            for cur_idx, cur_item in enumerate(list(queue_items)):
                if cur_item.task_id in processed_ids:
                    continue
                if allowed_ids is not None:
                    if cur_item.task_id in allowed_ids:
                        return cur_idx, cur_item
                elif (
                    not cur_item.status.startswith("已完成")
                    and not cur_item.status.startswith("已跳過")
                    and not cur_item.status.startswith(active_prefixes)
                ):
                    return cur_idx, cur_item
            return None

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    break
                try:
                    _wait_if_paused()
                except DownloadCancelledError:
                    break
                nxt = _next_target()
                if nxt is None:
                    break
                idx, item = nxt
                processed_ids.add(item.task_id)
                pos += 1
                remaining = sum(
                    1
                    for it in list(queue_items)
                    if it.task_id not in processed_ids
                    and (
                        (it.task_id in allowed_ids)
                        if allowed_ids is not None
                        else (
                            not it.status.startswith("已完成")
                            and not it.status.startswith("已跳過")
                            and not it.status.startswith(active_prefixes)
                        )
                    )
                )
                total = pos + 1 + remaining
                item.status = "處理中..."
                item.error = ""
                item.progress = 3
                item.downloaded_bytes = 0
                item.speed_bps = 0.0
                tracker.reset()
                if item_cb:
                    item_cb(idx, item)

                try:
                    _wait_if_paused(idx, item)
                    prep_kwargs: dict[str, object] = {"status_cb": status_cb}
                    if cancel_event is not None:
                        prep_kwargs["cancel_event"] = cancel_event
                    if getattr(self.prepare_gd_bundle, "__func__", None) is MusicPipeline.prepare_gd_bundle:
                        prep_kwargs["cross_source_rescue"] = True
                    bundle = self.prepare_gd_bundle(
                        item.track,
                        item.candidates or [item.track],
                        **prep_kwargs,  # type: ignore[arg-type]
                    )
                    if not bundle.selected_track.audio_url and self.gd_client.get_service_health()[0] == "offline":
                        _, gd_reason = self.gd_client.get_service_health()
                        suffix = f"（{gd_reason}）" if gd_reason else ""
                        raise GDServiceUnavailableError(
                            f"GD API 暫時無法連線{suffix}",
                            reason=gd_reason or "服務暫時中斷",
                        )
                    if bundle.selected_track.quality is not None:
                        item.quality_text = bundle.selected_track.quality.quality_label()
                        if bundle.selected_track.quality.total_bytes:
                            item.total_bytes = bundle.selected_track.quality.total_bytes
                    item.track = bundle.selected_track
                    item.progress = 12
                    if item_cb:
                        item_cb(idx, item)

                    last_emit = [0.0]

                    def _dl_prog(done_bytes: int, tot_bytes: int | None) -> None:
                        now = time.monotonic()
                        bps = tracker.update(done_bytes, now=now)
                        item.downloaded_bytes = done_bytes
                        if tot_bytes and tot_bytes > 0:
                            item.total_bytes = tot_bytes
                            item.progress = max(12, min(88, 12 + int(done_bytes * 76 / tot_bytes)))
                        item.speed_bps = bps
                        item.status = "下載中..."
                        if speed_cb and (now - last_emit[0] >= 0.12):
                            speed_cb(bps)
                        if item_cb and (now - last_emit[0] >= 0.12 or (tot_bytes and done_bytes >= tot_bytes)):
                            last_emit[0] = now
                            item_cb(idx, item)

                    def _queue_status(msg: str) -> None:
                        if status_cb:
                            status_cb(msg)
                        if "內嵌" in msg or "封裝" in msg:
                            item.status = "封面／歌詞封裝..."
                            item.speed_bps = 0.0
                            item.progress = max(item.progress, 92)
                            if item_cb:
                                item_cb(idx, item)

                    def _on_dl_pause(paused: bool) -> None:
                        if paused:
                            item.status = "已暫停"
                            item.speed_bps = 0.0
                            tracker.reset()
                            if speed_cb:
                                speed_cb(0.0)
                            if status_cb:
                                status_cb(f"已暫停：{item.track.name}")
                        else:
                            item.status = "下載中..."
                            if status_cb:
                                status_cb(f"繼續下載：{item.track.name}")
                        if item_cb:
                            item_cb(idx, item)

                    title = item.edited_title or bundle.selected_track.name
                    artist = item.edited_artist or bundle.selected_track.artist_str
                    album = item.edited_album or bundle.selected_track.album
                    lyrics_txt = (
                        item.edited_lyrics
                        if item.edited_lyrics is not None
                        else (bundle.lyrics.text if bundle.lyrics else "")
                    )
                    cached_preview = (
                        preview_cache_lookup(bundle.selected_track, self.settings.gd_audio_br)
                        if preview_cache_lookup is not None
                        else None
                    )
                    export_kwargs: dict[str, Any] = {
                        "title": title,
                        "artist": artist,
                        "album": album,
                        "track_number": item.edited_track_number,
                        "year": item.edited_year,
                        "album_artist": item.edited_album_artist,
                        "lyrics": lyrics_txt,
                        "cover": (item.selected_cover or bundle.cover),
                        "progress_cb": _dl_prog,
                        "status_cb": _queue_status,
                        "cancel_event": cancel_event,
                        "pre_downloaded_path": cached_preview,
                    }
                    if getattr(self.export_bundle, "__func__", None) is MusicPipeline.export_bundle:
                        export_kwargs["pause_event"] = pause_event
                        export_kwargs["on_pause_change"] = _on_dl_pause
                        export_kwargs["resume_key"] = item.task_id
                        export_kwargs["preserve_part_event"] = preserve_part_event
                    out_path = self.export_bundle(bundle, **export_kwargs)
                    item.output_path = out_path
                    item.progress = 100
                    item.speed_bps = 0.0
                    item.status = "已完成"
                    consecutive_outages = 0
                    ok += 1
                except OutputSkippedError as exc:
                    item.output_path = exc.existing_path
                    item.progress = 100
                    item.speed_bps = 0.0
                    item.error = ""
                    item.status = "已跳過（檔案已存在）"
                    consecutive_outages = 0
                    ok += 1
                except DownloadCancelledError:
                    item.speed_bps = 0.0
                    preserving = preserve_part_event is not None and preserve_part_event.is_set()
                    item.status = "待下載" if preserving else "已取消"
                    if item_cb:
                        item_cb(idx, item)
                    break
                except GDServiceUnavailableError as exc:
                    item.speed_bps = 0.0
                    item.error = str(exc)
                    item.status = f"失敗：{item.error}"
                    failed += 1
                    consecutive_outages += 1
                    if item_cb:
                        item_cb(idx, item)
                    if progress_cb:
                        progress_cb(pos + 1, total)
                    if consecutive_outages >= 2:
                        if status_cb:
                            status_cb("GD API 暫時無法連線，已暫停剩餘佇列任務")
                        break
                    continue
                except Exception as exc:
                    item.speed_bps = 0.0
                    item.error = str(exc) or exc.__class__.__name__
                    item.status = f"失敗：{item.error}"
                    failed += 1
                    consecutive_outages = 0

                if item_cb:
                    item_cb(idx, item)
                if progress_cb:
                    progress_cb(pos + 1, total)
        finally:
            if speed_cb:
                speed_cb(0.0)

        return ok, failed

    @staticmethod
    def _populate_batch_item_from_bundle(item: BatchItem, bundle: TrackBundle) -> None:
        orig = bundle.original_meta or {}
        item.bundle = bundle
        item.edited_title = bundle.selected_track.name
        item.edited_artist = bundle.selected_track.artist_str
        item.edited_album = bundle.selected_track.album
        item.edited_track_number = item.edited_track_number or orig.get("track_number", "")
        item.edited_year = item.edited_year or orig.get("year", "")
        item.edited_album_artist = item.edited_album_artist or orig.get("album_artist", "")
        item.edited_lyrics = bundle.lyrics.text if bundle.lyrics else ""
        item.edited_cover = bundle.cover
        item.error = ""
        item.status = "已備妥"

    def run_batch_match(
        self,
        items: list[BatchItem],
        *,
        status_cb: Callable[[str], None] | None = None,
        item_cb: Callable[[int, BatchItem], None] | None = None,
        progress_cb: Callable[[int, int | None], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, int]:
        """Auto-match all checked BatchItems lacking a bundle, isolating per-file failures."""
        targets = [(idx, item) for idx, item in enumerate(items) if item.checked]
        total = len(targets)
        ok = 0
        failed = 0

        for pos, (idx, item) in enumerate(targets):
            if cancel_event is not None and cancel_event.is_set():
                break
            if item.bundle is not None:
                ok += 1
                if progress_cb:
                    progress_cb(pos + 1, total)
                continue

            item.status = "匹配中..."
            if item_cb:
                item_cb(idx, item)

            try:
                bundle = self.prepare_local_file_auto(
                    item.audio_path,
                    status_cb=status_cb,
                    cancel_event=cancel_event,
                )
                self._populate_batch_item_from_bundle(item, bundle)
                ok += 1
            except DownloadCancelledError:
                item.status = "待處理"
                if item_cb:
                    item_cb(idx, item)
                break
            except Exception as exc:
                item.error = str(exc) or exc.__class__.__name__
                item.status = f"失敗：{item.error}"
                failed += 1

            if item_cb:
                item_cb(idx, item)
            if progress_cb:
                progress_cb(pos + 1, total)

        return ok, failed

    def run_batch_export(
        self,
        items: list[BatchItem],
        folder_name: str = "",
        *,
        status_cb: Callable[[str], None] | None = None,
        item_cb: Callable[[int, BatchItem], None] | None = None,
        progress_cb: Callable[[int, int | None], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, int, Path]:
        """Match (if needed) and embed all checked BatchItems into output subfolder or in-place."""
        cfg = replace(self.settings)
        targets = [(idx, item) for idx, item in enumerate(items) if item.checked]
        total = len(targets)
        out_root = (
            Path(cfg.output_dir) / sanitize_filename(folder_name)
            if folder_name.strip()
            else Path(cfg.output_dir)
        )
        ok = 0
        failed = 0
        used_dests: set[Path] = set()

        for pos, (idx, item) in enumerate(targets):
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                if item.bundle is None:
                    saved_edits = (
                        (
                            item.edited_title,
                            item.edited_artist,
                            item.edited_album,
                            item.edited_track_number,
                            item.edited_year,
                            item.edited_album_artist,
                            item.edited_lyrics,
                            item.edited_cover,
                        )
                        if item.has_user_edits
                        else None
                    )
                    item.status = "匹配中..."
                    if item_cb:
                        item_cb(idx, item)
                    try:
                        bundle = self.prepare_local_file_auto(
                            item.audio_path,
                            status_cb=status_cb,
                            cancel_event=cancel_event,
                        )
                        self._populate_batch_item_from_bundle(item, bundle)
                        if saved_edits is not None:
                            (
                                u_title,
                                u_artist,
                                u_album,
                                u_trk,
                                u_yr,
                                u_aa,
                                u_lyr,
                                u_cov,
                            ) = saved_edits
                            if u_title:
                                item.edited_title = u_title
                            if u_artist:
                                item.edited_artist = u_artist
                            if u_album:
                                item.edited_album = u_album
                            if u_trk:
                                item.edited_track_number = u_trk
                            if u_yr:
                                item.edited_year = u_yr
                            if u_aa:
                                item.edited_album_artist = u_aa
                            if u_lyr:
                                item.edited_lyrics = u_lyr
                            if u_cov is not None:
                                item.edited_cover = u_cov
                    except DownloadCancelledError:
                        raise
                    except Exception:
                        if not item.has_user_edits:
                            raise
                    if item_cb:
                        item_cb(idx, item)

                item.status = "內嵌中..."
                if item_cb:
                    item_cb(idx, item)
                if status_cb:
                    status_cb(f"正在內嵌輸出 ({pos + 1}/{total})：{item.audio_path.name}")

                sel_tr = item.bundle.selected_track if item.bundle is not None else None
                title = item.edited_title or (sel_tr.name if sel_tr is not None else item.audio_path.stem)
                artist = item.edited_artist or (sel_tr.artist_str if sel_tr is not None else "")
                album = item.edited_album or (sel_tr.album if sel_tr is not None else "")
                track_number = item.edited_track_number
                year = item.edited_year
                album_artist = item.edited_album_artist
                lyrics = item.edited_lyrics
                cover = item.edited_cover

                if cfg.local_overwrite_in_place:
                    dest_path = item.audio_path
                else:
                    ext = item.audio_path.suffix.lower()
                    rel_dest = format_output_relative_path(
                        cfg.filename_template,
                        title=title,
                        artist=artist,
                        album=album,
                        track_number=track_number,
                        year=year,
                        ext=ext,
                        fallback_stem=item.audio_path.stem,
                    )
                    raw_dest = out_root / rel_dest
                    raw_dest.parent.mkdir(parents=True, exist_ok=True)
                    resolved_dest, skipped = resolve_output_conflict(
                        raw_dest,
                        cfg.file_conflict_policy,
                        used_dests=used_dests,
                    )
                    if skipped or resolved_dest is None:
                        item.output_path = raw_dest
                        item.error = ""
                        item.status = "已跳過（檔案已存在）"
                        ok += 1
                        if item_cb:
                            item_cb(idx, item)
                        if progress_cb:
                            progress_cb(pos + 1, total)
                        continue
                    dest_path = resolved_dest

                embed_all_metadata(
                    item.audio_path,
                    dest_path,
                    title=title,
                    artist=artist,
                    album=album,
                    lyrics=lyrics,
                    cover=cover,
                    track_number=track_number,
                    year=year,
                    album_artist=album_artist,
                    preserve_original_cover=cfg.preserve_original_cover,
                )
                if cfg.export_sidecar_lrc:
                    write_sidecar_lrc(dest_path, lyrics)
                item.output_path = dest_path
                item.error = ""
                item.status = "已完成"
                ok += 1
            except DownloadCancelledError:
                item.status = "已備妥" if item.bundle is not None else "待處理"
                if item_cb:
                    item_cb(idx, item)
                break
            except Exception as exc:
                item.error = str(exc) or exc.__class__.__name__
                item.status = f"失敗：{item.error}"
                failed += 1

            if item_cb:
                item_cb(idx, item)
            if progress_cb:
                progress_cb(pos + 1, total)

        return ok, failed, out_root

    def refetch_lyrics(
        self,
        title: str,
        artists: list[str],
        album: str,
        duration_sec: float | None,
        gd_track: GDTrack | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> tuple[LyricResult | None, list[LyricResult]]:
        """Re-run LDDC verbatim original lyric search using user-edited track info."""
        cfg = replace(self.settings)
        fb = self._gd_lyric_fallback_factory(gd_track, cancel_event=cancel_event) if gd_track else None
        return fetch_best_lyrics(
            title=title,
            artists=artists,
            album=album,
            duration_sec=duration_sec,
            style=cfg.lyrics_style,
            ms_digits=cfg.lrc_ms_digits,
            gd_fallback_fn=fb,
            cancel_event=cancel_event,
            include_translation=cfg.include_translation_lyrics,
            force_refresh=True,
        )

    def _build_output_path(
        self,
        title: str,
        artist: str,
        ext: str,
        fallback_stem: str,
        *,
        album: str = "",
        track_number: str = "",
        year: str = "",
        settings: AppSettings | None = None,
    ) -> Path:
        cfg = settings or self.settings
        out_dir = Path(cfg.output_dir)
        rel = format_output_relative_path(
            cfg.filename_template,
            title=title,
            artist=artist,
            album=album,
            track_number=track_number,
            year=year,
            ext=ext,
            fallback_stem=fallback_stem,
        )
        full_path = out_dir / rel
        full_path.parent.mkdir(parents=True, exist_ok=True)
        return full_path

    def export_bundle(
        self,
        bundle: TrackBundle,
        *,
        title: str,
        artist: str,
        album: str,
        lyrics: str,
        cover: CoverArt | None,
        track_number: str = "",
        year: str = "",
        album_artist: str = "",
        progress_cb: Callable[[int, int | None], None] | None = None,
        status_cb: Callable[[str], None] | None = None,
        speed_cb: Callable[[float], None] | None = None,
        cancel_event: threading.Event | None = None,
        pause_event: threading.Event | None = None,
        on_pause_change: Callable[[bool], None] | None = None,
        pre_downloaded_path: Path | None = None,
        resume_key: str = "",
        preserve_part_event: threading.Event | None = None,
    ) -> Path:
        """Download (if GD mode) and atomically embed metadata, cover, and lyrics into one output file."""
        cfg = replace(self.settings)
        if bundle.local_audio_path is not None:
            src_path = bundle.local_audio_path
            if cfg.local_overwrite_in_place:
                dest_path = src_path
            else:
                raw_dest = self._build_output_path(
                    title,
                    artist,
                    src_path.suffix.lower(),
                    src_path.stem,
                    album=album,
                    track_number=track_number,
                    year=year,
                    settings=cfg,
                )
                resolved_dest, skipped = resolve_output_conflict(raw_dest, cfg.file_conflict_policy)
                if skipped or resolved_dest is None:
                    raise OutputSkippedError(raw_dest)
                dest_path = resolved_dest
            if status_cb:
                status_cb("正在內嵌歌名、歌手、專輯、封面與逐字歌詞...")
            out = embed_all_metadata(
                src_path,
                dest_path,
                title=title,
                artist=artist,
                album=album,
                lyrics=lyrics,
                cover=cover,
                track_number=track_number,
                year=year,
                album_artist=album_artist,
                preserve_original_cover=cfg.preserve_original_cover,
            )
            if cfg.export_sidecar_lrc:
                write_sidecar_lrc(out, lyrics)
            return out

        track = bundle.selected_track
        if not track.audio_url or track.quality is None:
            raise ValueError("此曲目沒有可下載的音訊串流")
        if cfg.effective_strict_24bit and not track.quality.is_24bit_lossless:
            raise ValueError(
                f"已啟用「僅限 24-bit 無損」，但此曲目前僅提供 {track.quality.quality_label()}。"
            )

        ext = track.quality.extension or ".flac"
        raw_dest = self._build_output_path(
            title,
            artist,
            ext,
            track.name,
            album=album,
            track_number=track_number,
            year=year,
            settings=cfg,
        )
        resolved_dest, skipped = resolve_output_conflict(raw_dest, cfg.file_conflict_policy)
        if skipped or resolved_dest is None:
            raise OutputSkippedError(raw_dest)
        dest_path = resolved_dest
        dest_path.parent.mkdir(parents=True, exist_ok=True)

        clean_resume_key = re.sub(r"[^A-Za-z0-9_-]", "", str(resume_key or ""))
        if clean_resume_key:
            raw_tmp_path = dest_path.parent / f".mtb_dl_{clean_resume_key}{ext}"
        else:
            fd, raw_tmp = tempfile.mkstemp(
                prefix=".mtb_dl_",
                suffix=ext,
                dir=dest_path.parent,
            )
            os.close(fd)
            raw_tmp_path = Path(raw_tmp)

        tracker = SpeedTracker()
        last_emit = [0.0]

        def _wrapped_progress(done_bytes: int, total_bytes: int | None) -> None:
            now = time.monotonic()
            bps = tracker.update(done_bytes, now=now) if speed_cb else 0.0
            is_boundary = (done_bytes == 0) or (total_bytes is not None and done_bytes >= total_bytes)
            if is_boundary or (now - last_emit[0] >= 0.12):
                last_emit[0] = now
                if speed_cb:
                    speed_cb(bps)
                if progress_cb:
                    progress_cb(done_bytes, total_bytes)

        try:
            used_cached_file = False
            embed_src_path = raw_tmp_path
            if pre_downloaded_path is not None and pre_downloaded_path.is_file():
                try:
                    cached_sz = pre_downloaded_path.stat().st_size
                except OSError:
                    cached_sz = 0
                if cached_sz > 0:
                    if status_cb:
                        status_cb(f"正在使用本機試聽快取 ({track.quality.quality_label()})...")
                    embed_src_path = pre_downloaded_path
                    if progress_cb:
                        progress_cb(cached_sz, cached_sz)
                    used_cached_file = True

            if not used_cached_file:
                import httpx

                def _handle_pause(paused: bool) -> None:
                    if paused:
                        tracker.reset()
                        if speed_cb:
                            speed_cb(0.0)
                        if status_cb:
                            status_cb("下載已暫停")
                    else:
                        if status_cb:
                            status_cb(f"正在從 {track.source_label} 繼續下載 ({track.quality.quality_label()})...")
                    if on_pause_change is not None:
                        on_pause_change(paused)

                def _refresh_expired_url(status_code: int) -> str:
                    nonlocal track, ext, dest_path
                    if status_cb:
                        status_cb(f"串流連結已過期（HTTP {status_code}），正在向 GD 重新取得連結...")
                    self.gd_client.invalidate_track_audio_cache(track.source, track.id)
                    self.invalidate_bundle_cache(source=track.source, track_id=track.id)
                    refreshed, had_transient = self._safe_probe_track(
                        track,
                        br=cfg.gd_audio_br,
                        allow_downgrade=not cfg.effective_strict_24bit,
                        cancel_event=cancel_event,
                    )
                    if not refreshed.audio_url or refreshed.quality is None:
                        gd_state, gd_reason = (
                            self.gd_client.get_service_health()
                            if hasattr(self.gd_client, "get_service_health")
                            else ("ok", "")
                        )
                        if gd_state == "offline" or had_transient:
                            suffix = f"（{gd_reason}）" if gd_reason else ""
                            raise GDServiceUnavailableError(
                                f"下載連結已過期（HTTP {status_code}），但 GD API 暫時無法連線{suffix}，請稍後重試",
                                status_code=status_code,
                                source=track.source,
                                reason=gd_reason or "服務暫時中斷",
                                host_wide=(gd_state == "offline"),
                            )
                        raise RuntimeError(
                            f"{track.source_label} 音訊串流連結已失效或找不到檔案（HTTP {status_code}），請重新選取曲目或切換其他音源"
                        )
                    if refreshed.audio_url == track.audio_url:
                        raise RuntimeError(
                            f"{track.source_label} 音訊串流連結已失效（HTTP {status_code}），請重新選取曲目或切換其他音源"
                        )
                    if cfg.effective_strict_24bit and not refreshed.quality.is_24bit_lossless:
                        raise ValueError(
                            f"已啟用「僅限 24-bit 無損」，重新取得連結後僅提供 {refreshed.quality.quality_label()}。"
                        )

                    old_ext = ext
                    old_bytes = track.quality.total_bytes if track.quality else None
                    new_ext = refreshed.quality.extension or ext
                    new_bytes = refreshed.quality.total_bytes
                    spec_changed = (new_ext != old_ext) or (
                        old_bytes is not None and new_bytes is not None and old_bytes != new_bytes
                    )
                    part_file = raw_tmp_path.with_name(raw_tmp_path.name + ".part")
                    if spec_changed and part_file.exists():
                        part_file.unlink(missing_ok=True)
                    if new_ext != ext:
                        ext = new_ext
                        alt_raw = self._build_output_path(
                            title,
                            artist,
                            new_ext,
                            refreshed.name,
                            album=album,
                            track_number=track_number,
                            year=year,
                            settings=cfg,
                        )
                        alt_resolved, alt_skipped = resolve_output_conflict(alt_raw, cfg.file_conflict_policy)
                        if alt_skipped or alt_resolved is None:
                            raise OutputSkippedError(alt_raw)
                        dest_path = alt_resolved

                    bundle.selected_track = refreshed
                    track = refreshed
                    resuming = part_file.is_file() and part_file.stat().st_size > 0
                    if status_cb:
                        verb = "從斷點繼續下載" if resuming else "下載音訊"
                        status_cb(
                            f"串流連結已重新取得，正從 {track.source_label} {verb} ({track.quality.quality_label()})..."
                        )
                    return refreshed.audio_url

                dl_fn = self.gd_client.download_audio
                is_native_dl = getattr(dl_fn, "__func__", None) is GDClient.download_audio
                dl_params: Any = None
                if not is_native_dl:
                    try:
                        dl_params = inspect.signature(dl_fn).parameters
                    except (TypeError, ValueError):
                        dl_params = {}
                dl_extra: dict[str, Any] = {}
                if pause_event is not None and (is_native_dl or "pause_event" in dl_params):
                    dl_extra["pause_event"] = pause_event
                    dl_extra["on_pause_change"] = _handle_pause
                supports_refresher = is_native_dl or (dl_params is not None and "url_refresher" in dl_params)
                if supports_refresher:
                    dl_extra["url_refresher"] = _refresh_expired_url
                if clean_resume_key and (is_native_dl or (dl_params is not None and "keep_part_on_error" in dl_params)):
                    dl_extra["keep_part_on_error"] = True
                if (
                    clean_resume_key
                    and preserve_part_event is not None
                    and (is_native_dl or (dl_params is not None and "preserve_part_event" in dl_params))
                ):
                    dl_extra["preserve_part_event"] = preserve_part_event

                if status_cb:
                    status_cb(f"正在從 {track.source_label} 下載音訊 ({track.quality.quality_label()})...")
                try:
                    dl_fn(
                        track.audio_url,
                        raw_tmp_path,
                        progress_cb=_wrapped_progress if (progress_cb or speed_cb) else None,
                        cancel_event=cancel_event,
                        **dl_extra,
                    )
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if supports_refresher or status_code not in (401, 403, 404, 410):
                        raise
                    refreshed_url = _refresh_expired_url(status_code)
                    try:
                        dl_fn(
                            refreshed_url,
                            raw_tmp_path,
                            progress_cb=_wrapped_progress if (progress_cb or speed_cb) else None,
                            cancel_event=cancel_event,
                            **dl_extra,
                        )
                    except httpx.HTTPStatusError as exc2:
                        raise RuntimeError(
                            f"{track.source_label} 音訊下載失敗（HTTP {exc2.response.status_code}），請重新選取曲目或切換其他音源"
                        ) from exc2
            if speed_cb:
                speed_cb(0.0)
            if status_cb:
                status_cb("正在內嵌歌名、歌手、專輯、封面與逐字歌詞...")
            out = embed_all_metadata(
                embed_src_path,
                dest_path,
                title=title,
                artist=artist,
                album=album,
                lyrics=lyrics,
                cover=cover,
                track_number=track_number,
                year=year,
                album_artist=album_artist,
                preserve_original_cover=cfg.preserve_original_cover,
                consume_source=not used_cached_file,
            )
            if clean_resume_key:
                raw_tmp_path.with_name(raw_tmp_path.name + ".part").unlink(missing_ok=True)
            if cfg.export_sidecar_lrc:
                write_sidecar_lrc(out, lyrics)
            return out
        except DownloadCancelledError:
            preserve = preserve_part_event is not None and preserve_part_event.is_set()
            if clean_resume_key and not preserve:
                raw_tmp_path.with_name(raw_tmp_path.name + ".part").unlink(missing_ok=True)
            raise
        finally:
            if speed_cb:
                speed_cb(0.0)
            if raw_tmp_path.exists():
                raw_tmp_path.unlink(missing_ok=True)
