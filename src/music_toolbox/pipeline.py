"""End-to-end orchestration pipeline for GD download and local audio completion."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from typing import Callable, Sequence

from .audio_probe import parse_filename_query, read_local_audio_info
from .duplicate_guard import build_local_search_query
from .formatting import SpeedTracker
from .gd_client import DownloadCancelledError, GDClient, GDServiceUnavailableError
from .io_utils import atomic_write_text
from .lyrics_service import fetch_best_lyrics
from .matcher import is_same_song, score_gd_candidate, select_best_audio_candidate
from .models import (
    GD_VALID_BRS,
    AppSettings,
    BatchItem,
    CoverArt,
    FileConflictPolicy,
    GDQueueItem,
    GDTrack,
    LyricResult,
    TrackBundle,
    gd_quality_label,
    normalize_gd_source_id,
)
from .tagger import embed_all_metadata, extract_embedded_cover, sanitize_filename

SUPPORTED_AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".wav", ".ogg", ".opus"}

FILENAME_TEMPLATE_PRESETS: tuple[tuple[str, str], ...] = (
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
    tmpl = (template or "").strip() or "{artist} - {title}"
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
            rate_limit_state_path=Path(tempfile.gettempdir()) / "music_toolbox_rate_limit.json",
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
        custom_sources: Sequence[str] | None = None,
    ) -> list[str]:
        """Expand a toolbar/settings source mode into a deduplicated list of GD API source IDs."""
        mode = str(source_mode or "auto").strip().lower()
        if mode == "auto":
            return list(self.gd_client.SUPPORTED_SOURCES)
        if mode == "custom":
            raw_list = custom_sources if custom_sources is not None else self.settings.gd_custom_sources
            clean: list[str] = []
            seen: set[str] = set()
            for item in raw_list:
                sid = normalize_gd_source_id(item)
                if sid and sid not in seen:
                    seen.add(sid)
                    clean.append(sid)
            return clean or list(self.gd_client.SUPPORTED_SOURCES)
        sid = normalize_gd_source_id(mode)
        return [sid] if sid else list(self.gd_client.SUPPORTED_SOURCES)

    def search_gd(
        self,
        keyword: str,
        source_mode: str = "auto",
        expected_artist: str | None = None,
        expected_title: str | None = None,
        *,
        custom_sources: Sequence[str] | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]:
        """Search GD Studio public API across default, single, or custom sources and rank matches."""
        sources = self.resolve_search_sources(source_mode, custom_sources=custom_sources)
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

    def resolve_best_version(
        self,
        selected: GDTrack,
        all_candidates: list[GDTrack],
        strict_24bit: bool,
        *,
        target_br: int | None = None,
        probe_mode: str | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> tuple[GDTrack, list[GDTrack], str]:
        """Probe selected track and optionally counterparts according to `probe_mode` (`smart` / `all` / `selected_only`)."""
        br = target_br if target_br in GD_VALID_BRS else (
            self.settings.gd_audio_br if self.settings.gd_audio_br in GD_VALID_BRS else 999
        )
        effective_strict = bool(strict_24bit and br == 999)
        raw_mode = str(probe_mode if probe_mode is not None else self.settings.gd_probe_mode).strip().lower()
        mode = raw_mode if raw_mode in ("smart", "all", "selected_only") else "smart"

        def _safe_probe(target: GDTrack) -> GDTrack:
            import httpx

            try:
                return self.gd_client.probe_track_audio(
                    target,
                    br=br,
                    cancel_event=cancel_event,
                    wait_cb=wait_cb,
                )
            except DownloadCancelledError:
                raise
            except (httpx.HTTPError, ValueError, GDServiceUnavailableError):
                return replace(target, audio_url="", quality=None)

        probed_selected = _safe_probe(selected)
        probed_list: list[GDTrack] = [probed_selected]

        selected_hit = bool(
            probed_selected.audio_url
            and probed_selected.quality is not None
            and probed_selected.quality.downgraded_from_br is None
            and (not effective_strict or probed_selected.quality.is_24bit_lossless)
        )
        should_probe_counterparts = (mode == "all") or (mode == "smart" and not selected_hit)

        if should_probe_counterparts:
            seen_sources = {selected.source}
            for cand in all_candidates:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelledError("已取消")
                if cand.source in seen_sources:
                    continue
                if not is_same_song(selected, cand):
                    continue
                probed_cand = _safe_probe(cand)
                if probed_cand.audio_url and is_same_song(probed_selected, probed_cand):
                    probed_list.append(probed_cand)
                    seen_sources.add(cand.source)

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
    ) -> TrackBundle:
        """Resolve best GD audio version, high-res cover, and LDDC verbatim original lyrics with 15m caching."""
        cfg = replace(self.settings)
        eff_probe = str(probe_mode if probe_mode is not None else cfg.gd_probe_mode).strip().lower()
        if eff_probe not in ("smart", "all", "selected_only"):
            eff_probe = "smart"
        bundle_key = (
            cfg.gd_audio_br,
            cfg.effective_strict_24bit,
            eff_probe,
            selected.source,
            selected.id,
            cfg.lyrics_style.value,
            cfg.lrc_ms_digits,
            cfg.include_translation_lyrics,
        )
        if not force_refresh:
            cached_bundle = self._bundle_cache_get(bundle_key)
            if cached_bundle is not None:
                return replace(cached_bundle)

        if status_cb:
            status_cb("正在探測音質與串流...")
        best_track, counterparts, note = self.resolve_best_version(
            selected,
            all_candidates,
            strict_24bit=cfg.effective_strict_24bit,
            target_br=cfg.gd_audio_br,
            probe_mode=eff_probe,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )

        if status_cb:
            status_cb("正在取得高解析封面...")
        cover_candidates = self.gd_client.fetch_cover_candidates(
            best_track,
            counterparts,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )
        cover = cover_candidates[0] if cover_candidates else None

        if status_cb:
            status_cb("正在抓取逐字原文歌詞...")
        duration_sec = best_track.quality.duration_sec if best_track.quality else None
        best_lyric, lyric_candidates = fetch_best_lyrics(
            title=best_track.name,
            artists=best_track.artists,
            album=best_track.album,
            duration_sec=duration_sec,
            style=cfg.lyrics_style,
            ms_digits=cfg.lrc_ms_digits,
            gd_fallback_fn=self._gd_lyric_fallback_factory(
                best_track,
                selected,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            ),
            cancel_event=cancel_event,
            include_translation=cfg.include_translation_lyrics,
        )

        result = TrackBundle(
            selected_track=best_track,
            probed_counterparts=counterparts,
            cover=cover,
            cover_candidates=cover_candidates,
            lyrics=best_lyric,
            lyric_candidates=lyric_candidates,
            selection_note=note,
        )
        if best_track.audio_url and best_track.quality is not None:
            self._bundle_cache_set(bundle_key, result)
        return result

    def prepare_local_bundle(
        self,
        local_path: Path,
        selected: GDTrack,
        status_cb: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> TrackBundle:
        """Read local audio technical specs and fetch GD metadata/cover + LDDC verbatim lyrics."""
        cfg = replace(self.settings)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")
        if status_cb:
            status_cb("正在讀取本地音訊資訊...")
        local_quality, existing_meta = read_local_audio_info(local_path)

        if status_cb:
            status_cb("正在取得高解析封面...")
        cover_candidates = self.gd_client.fetch_cover_candidates(
            selected,
            (),
            cancel_event=cancel_event,
            wait_cb=wait_cb,
        )
        embedded_cover = extract_embedded_cover(local_path)
        if embedded_cover is not None and all(c.data != embedded_cover.data for c in cover_candidates):
            cover_candidates.append(embedded_cover)
        cover = cover_candidates[0] if cover_candidates else None

        if status_cb:
            status_cb("正在抓取逐字原文歌詞...")
        title = selected.name or existing_meta.get("title", "")
        artists = selected.artists or ([existing_meta["artist"]] if existing_meta.get("artist") else [])
        album = selected.album or existing_meta.get("album", "")
        best_lyric, lyric_candidates = fetch_best_lyrics(
            title=title,
            artists=artists,
            album=album,
            duration_sec=local_quality.duration_sec,
            style=cfg.lyrics_style,
            ms_digits=cfg.lrc_ms_digits,
            gd_fallback_fn=self._gd_lyric_fallback_factory(
                selected,
                cancel_event=cancel_event,
                wait_cb=wait_cb,
            ),
            cancel_event=cancel_event,
            include_translation=cfg.include_translation_lyrics,
        )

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
        try:
            _, existing_meta = read_local_audio_info(local_path)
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
            cands = self.gd_client.search_fast_for_local(
                query,
                count=8,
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

        return self.prepare_local_bundle(
            local_path,
            cands[0],
            status_cb=status_cb,
            cancel_event=cancel_event,
            wait_cb=wait_cb,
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
        cands = self.gd_client.search_both(
            search_kw,
            count=8,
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

        def _next_target() -> tuple[int, GDQueueItem] | None:
            for cur_idx, cur_item in enumerate(list(queue_items)):
                if cur_item.task_id in processed_ids:
                    continue
                if allowed_ids is not None:
                    if cur_item.task_id in allowed_ids:
                        return cur_idx, cur_item
                elif not cur_item.status.startswith("已完成") and not cur_item.status.startswith("已跳過"):
                    return cur_idx, cur_item
            return None

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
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
                        else (not it.status.startswith("已完成") and not it.status.startswith("已跳過"))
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
                    prep_kwargs: dict[str, object] = {"status_cb": status_cb}
                    if cancel_event is not None:
                        prep_kwargs["cancel_event"] = cancel_event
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

                    title = bundle.selected_track.name
                    artist = bundle.selected_track.artist_str
                    album = bundle.selected_track.album
                    lyrics_txt = bundle.lyrics.text if bundle.lyrics else ""
                    cached_preview = (
                        preview_cache_lookup(bundle.selected_track, self.settings.gd_audio_br)
                        if preview_cache_lookup is not None
                        else None
                    )
                    out_path = self.export_bundle(
                        bundle,
                        title=title,
                        artist=artist,
                        album=album,
                        lyrics=lyrics_txt,
                        cover=(item.selected_cover or bundle.cover),
                        progress_cb=_dl_prog,
                        status_cb=_queue_status,
                        cancel_event=cancel_event,
                        pre_downloaded_path=cached_preview,
                    )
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
                    item.status = "已取消"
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
                    item.status = "匹配中..."
                    if item_cb:
                        item_cb(idx, item)
                    bundle = self.prepare_local_file_auto(
                        item.audio_path,
                        status_cb=status_cb,
                        cancel_event=cancel_event,
                    )
                    self._populate_batch_item_from_bundle(item, bundle)
                    if item_cb:
                        item_cb(idx, item)

                item.status = "內嵌中..."
                if item_cb:
                    item_cb(idx, item)
                if status_cb:
                    status_cb(f"正在內嵌輸出 ({pos + 1}/{total})：{item.audio_path.name}")

                title = item.edited_title or item.bundle.selected_track.name
                artist = item.edited_artist or item.bundle.selected_track.artist_str
                album = item.edited_album or item.bundle.selected_track.album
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
        pre_downloaded_path: Path | None = None,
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
            if pre_downloaded_path is not None and pre_downloaded_path.is_file():
                try:
                    cached_sz = pre_downloaded_path.stat().st_size
                except OSError:
                    cached_sz = 0
                if cached_sz > 0:
                    if status_cb:
                        status_cb(f"正在使用本機試聽快取 ({track.quality.quality_label()})...")
                    shutil.copy2(pre_downloaded_path, raw_tmp_path)
                    if progress_cb:
                        progress_cb(cached_sz, cached_sz)
                    used_cached_file = True

            if not used_cached_file:
                import httpx

                if status_cb:
                    status_cb(f"正在從 {track.source_label} 下載音訊 ({track.quality.quality_label()})...")
                try:
                    self.gd_client.download_audio(
                        track.audio_url,
                        raw_tmp_path,
                        progress_cb=_wrapped_progress if (progress_cb or speed_cb) else None,
                        cancel_event=cancel_event,
                    )
                except httpx.HTTPStatusError as exc:
                    status_code = exc.response.status_code
                    if status_code not in (403, 404, 410):
                        raise
                    # Signed CDN link may have expired between probing and download; refresh once and retry
                    self.gd_client.invalidate_track_audio_cache(track.source, track.id)
                    self.invalidate_bundle_cache(source=track.source, track_id=track.id)
                    refreshed = self.gd_client.probe_track_audio(
                        track,
                        br=cfg.gd_audio_br,
                        cancel_event=cancel_event,
                    )
                    if (
                        not refreshed.audio_url
                        or refreshed.quality is None
                        or refreshed.audio_url == track.audio_url
                    ):
                        raise RuntimeError(
                            f"{track.source_label} 音訊串流連結已失效或找不到檔案（HTTP {status_code}），請重新選取曲目或切換其他音源"
                        ) from exc
                    if cfg.effective_strict_24bit and not refreshed.quality.is_24bit_lossless:
                        raise ValueError(
                            f"已啟用「僅限 24-bit 無損」，重新取得連結後僅提供 {refreshed.quality.quality_label()}。"
                        ) from exc
                    bundle.selected_track = refreshed
                    track = refreshed
                    new_ext = refreshed.quality.extension or ext
                    if new_ext != ext:
                        alt_raw = self._build_output_path(
                            title,
                            artist,
                            new_ext,
                            track.name,
                            album=album,
                            track_number=track_number,
                            year=year,
                            settings=cfg,
                        )
                        alt_resolved, alt_skipped = resolve_output_conflict(alt_raw, cfg.file_conflict_policy)
                        if alt_skipped or alt_resolved is None:
                            raise OutputSkippedError(alt_raw)
                        dest_path = alt_resolved
                    if status_cb:
                        status_cb(
                            f"串流連結已重新取得，正從 {track.source_label} 下載音訊 ({track.quality.quality_label()})..."
                        )
                    try:
                        self.gd_client.download_audio(
                            track.audio_url,
                            raw_tmp_path,
                            progress_cb=_wrapped_progress if (progress_cb or speed_cb) else None,
                            cancel_event=cancel_event,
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
                raw_tmp_path,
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
        finally:
            if speed_cb:
                speed_cb(0.0)
            if raw_tmp_path.exists():
                raw_tmp_path.unlink(missing_ok=True)
