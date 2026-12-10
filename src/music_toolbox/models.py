"""Core data models for Music Toolbox."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Sequence

# Official GD Studio public API sources: (id, display_label, currently_stable_in_public_api)
GD_SOURCE_CATALOG: tuple[tuple[str, str, bool], ...] = (
    ("joox", "JOOX", True),
    ("netease", "網易雲", True),
    ("bilibili", "B 站", True),
    ("tencent", "QQ 音樂", False),
    ("kuwo", "酷我", False),
    ("tidal", "Tidal", False),
    ("qobuz", "Qobuz", False),
    ("apple", "Apple Music", False),
    ("ytmusic", "YouTube Music", False),
    ("spotify", "Spotify", False),
)

_GD_SOURCE_LABELS: dict[str, str] = {sid: lbl for sid, lbl, _ in GD_SOURCE_CATALOG}
_GD_SOURCE_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

# Official GD Studio API `br` quality tiers: (br_value, full_label, compact_label)
GD_QUALITY_OPTIONS: tuple[tuple[int, str, str], ...] = (
    (999, "24-bit 無損 (999)", "24-bit 無損"),
    (740, "16-bit 無損 (740)", "16-bit 無損"),
    (320, "320 kbps 高品質", "320K 高品質"),
    (192, "192 kbps 較高音質", "192K 較高"),
    (128, "128 kbps 標準音質", "128K 標準"),
)
GD_VALID_BRS: tuple[int, ...] = tuple(br for br, _, _ in GD_QUALITY_OPTIONS)

# GD counterpart audio probing strategies: (mode_id, display_label)
GD_PROBE_MODES: tuple[tuple[str, str], ...] = (
    ("smart", "按需探測（命中即停，省額度）"),
    ("all", "全音源自動比對最高音質"),
    ("selected_only", "僅探測所選音源"),
)


def normalize_gd_source_id(raw: str) -> str:
    """Validate and normalize a GD API source identifier, returning '' when invalid."""
    cleaned = str(raw or "").strip().lower()
    return cleaned if _GD_SOURCE_TOKEN_RE.fullmatch(cleaned) else ""


def gd_source_label(source: str) -> str:
    """Human-readable Traditional Chinese / brand name for a GD source identifier."""
    key = str(source or "").strip().lower()
    if key in _GD_SOURCE_LABELS:
        return _GD_SOURCE_LABELS[key]
    if key.endswith("_album"):
        base = key[:-6]
        return f"{_GD_SOURCE_LABELS.get(base, base)}（專輯）"
    if key.endswith("_playlist"):
        base = key[:-9]
        return f"{_GD_SOURCE_LABELS.get(base, base)}（歌單）"
    return str(source or "")


def gd_quality_label(br: int, *, short: bool = False) -> str:
    """Return human-readable label for a GD API `br` quality tier."""
    for val, full_lbl, short_lbl in GD_QUALITY_OPTIONS:
        if val == br:
            return short_lbl if short else full_lbl
    return f"{br} kbps"


def format_gd_sources_summary(sources: Sequence[str], *, compact: bool = False) -> str:
    """Format a concise summary of selected custom GD sources for toolbar / settings UI."""
    clean = [s for s in (normalize_gd_source_id(x) for x in sources) if s]
    if not clean:
        clean = ["joox", "netease"]
    if len(clean) == 1:
        lbl = gd_source_label(clean[0])
        return f"自訂（{lbl}）" if compact else lbl
    if compact:
        return f"自訂（{len(clean)} 源）"
    return " · ".join(gd_source_label(s) for s in clean)


class DownloadCancelledError(Exception):
    """Raised when a user cancels an in-progress download."""


class FileConflictPolicy(Enum):
    """Output strategy when a destination audio file already exists on disk."""

    OVERWRITE = "overwrite"
    SKIP = "skip"
    RENAME = "rename"

    @property
    def label(self) -> str:
        match self:
            case FileConflictPolicy.OVERWRITE:
                return "覆寫同名檔案"
            case FileConflictPolicy.SKIP:
                return "跳過已存在檔案"
            case FileConflictPolicy.RENAME:
                return "自動編號改名，例如 (2)"


class CloseBehavior(Enum):
    """Action taken when the user clicks the main window close button."""

    ASK = "ask"
    MINIMIZE_TO_TRAY = "tray"
    EXIT = "exit"

    @property
    def label(self) -> str:
        match self:
            case CloseBehavior.ASK:
                return "每次詢問"
            case CloseBehavior.MINIMIZE_TO_TRAY:
                return "縮小至系統匣"
            case CloseBehavior.EXIT:
                return "直接退出"


class LyricsStyle(Enum):
    """Output lyric format styles supported by LDDC conversion and plain-text stripping."""

    ENHANCED_LRC = "enhanced_lrc"
    VERBATIM_LRC = "verbatim_lrc"
    LINE_LRC = "line_lrc"
    PLAIN_TEXT = "plain_text"

    @property
    def label(self) -> str:
        match self:
            case LyricsStyle.ENHANCED_LRC:
                return "增強型逐字 ([mm:ss]<mm:ss>字) · 相容度：中（逐字播放器）"
            case LyricsStyle.VERBATIM_LRC:
                return "方括弧逐字 ([mm:ss]字[mm:ss]) · 相容度：低（少數逐字引擎）"
            case LyricsStyle.LINE_LRC:
                return "逐行 LRC ([mm:ss]整行) · 相容度：高（通用同步播放器）"
            case LyricsStyle.PLAIN_TEXT:
                return "純文字（無時間戳）· 相容度：最高（內建播放器／靜態）"

    @property
    def short_label(self) -> str:
        """Compact label with compatibility level for MainWindow inline selector."""
        match self:
            case LyricsStyle.ENHANCED_LRC:
                return "增強型逐字 · 相容度：中"
            case LyricsStyle.VERBATIM_LRC:
                return "方括弧逐字 · 相容度：低"
            case LyricsStyle.LINE_LRC:
                return "逐行 LRC · 相容度：高"
            case LyricsStyle.PLAIN_TEXT:
                return "純文字（無時間戳）· 相容度：最高"


@dataclass(slots=True)
class AudioQualityInfo:
    """Measured or parsed technical metadata for a remote or local audio stream."""

    is_flac: bool = False
    bits_per_sample: int | None = None
    sample_rate_hz: int | None = None
    channels: int | None = None
    duration_sec: float | None = None
    total_bytes: int | None = None
    reported_br: int | None = None
    extension: str = ".flac"
    mime_type: str = ""
    downgraded_from_br: int | None = None

    @property
    def is_24bit_lossless(self) -> bool:
        """Return True only when the stream is verified 24-bit FLAC."""
        return self.is_flac and self.bits_per_sample == 24

    def compact_label(self) -> str:
        """Format a short single-line label suitable for compact table columns."""
        if self.is_flac:
            return f"{self.bits_per_sample}-bit FLAC" if self.bits_per_sample else "FLAC"
        fmt = (self.extension or "").lstrip(".").upper() or "音訊"
        if self.reported_br and self.reported_br > 0:
            return f"{self.reported_br}K {fmt}"
        return fmt

    def quality_label(self) -> str:
        """Format a concise human-readable quality badge."""
        parts: list[str] = []
        if self.is_flac:
            if self.bits_per_sample:
                parts.append(f"{self.bits_per_sample}-bit FLAC")
            else:
                parts.append("FLAC")
        elif self.extension:
            parts.append(self.extension.lstrip(".").upper())
        else:
            parts.append("未知格式")

        if self.sample_rate_hz:
            khz = self.sample_rate_hz / 1000.0
            parts.append(f"{khz:g} kHz")

        if self.total_bytes:
            mib = self.total_bytes / (1024 * 1024)
            parts.append(f"{mib:.1f} MiB")
        elif self.reported_br and self.reported_br > 0:
            parts.append(f"{self.reported_br} kbps")

        return " · ".join(parts)


@dataclass(slots=True)
class GDTrack:
    """Track candidate returned by GD Studio API."""

    id: str
    name: str
    artists: list[str]
    album: str
    pic_id: str
    lyric_id: str
    source: str
    match_score: float = 0.0
    is_variant_penalized: bool = False
    audio_url: str = ""
    quality: AudioQualityInfo | None = None

    @property
    def artist_str(self) -> str:
        """Return slash-delimited artist string."""
        return " / ".join(a for a in self.artists if a)

    @property
    def source_label(self) -> str:
        """Human-readable GD source name."""
        return gd_source_label(self.source)


@dataclass(slots=True)
class CoverArt:
    """Validated cover art payload ready for preview and container embedding."""

    data: bytes
    mime: str
    width: int
    height: int
    source_url: str = ""
    source_label: str = ""


@dataclass(slots=True)
class LyricResult:
    """Fetched lyric payload with provenance metadata."""

    text: str
    source_label: str
    is_verbatim: bool
    raw_source: str
    match_score: float = 0.0
    track_summary: str = ""
    censor_count: int = 0
    uncensored_from: str = ""
    short_source: str = ""
    raw_lyrics: Any = None
    raw_text: str = ""
    offset_ms: int = 0

    def display_label(self) -> str:
        """Build a concise, untruncated candidate label prefixed with verbatim/line type."""
        src_name = self.short_source or self.raw_source or self.source_label
        if self.is_verbatim:
            if self.censor_count > 0 and self.uncensored_from:
                head = f"[逐字 · 含*遮蔽({self.censor_count})] {src_name}（已部分還原）"
            elif self.censor_count > 0:
                head = f"[逐字 · 含*遮蔽({self.censor_count})] {src_name}"
            elif self.uncensored_from:
                head = f"[逐字] {src_name}（已還原*）"
            else:
                head = f"[逐字] {src_name}"
        else:
            if self.censor_count > 0:
                head = f"[逐行 · 含*遮蔽({self.censor_count})] {src_name}"
            else:
                head = f"[逐行] {src_name}"
        return f"{head} · {self.track_summary}" if self.track_summary else head


@dataclass(slots=True)
class BatchItem:
    """One local audio entry inside a batch folder completion queue."""

    audio_path: Path
    checked: bool = True
    status: str = "待處理"
    error: str = ""
    bundle: TrackBundle | None = None
    edited_title: str = ""
    edited_artist: str = ""
    edited_album: str = ""
    edited_lyrics: str = ""
    edited_cover: CoverArt | None = None
    edited_track_number: str = ""
    edited_year: str = ""
    edited_album_artist: str = ""
    output_path: Path | None = None


@dataclass(slots=True)
class GDQueueItem:
    """One GD track queued for batch high-res download and tag embedding."""

    track: GDTrack
    candidates: list[GDTrack] = field(default_factory=list)
    status: str = "待下載"
    error: str = ""
    output_path: Path | None = None
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    progress: int = 0
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    created_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M"))
    quality_text: str = ""
    selected_cover: CoverArt | None = None


@dataclass(slots=True)
class TrackBundle:
    """Resolved track metadata, audio probe, cover art, and lyric candidates."""

    selected_track: GDTrack
    probed_counterparts: list[GDTrack] = field(default_factory=list)
    local_audio_path: Path | None = None
    local_quality: AudioQualityInfo | None = None
    cover: CoverArt | None = None
    cover_candidates: list[CoverArt] = field(default_factory=list)
    lyrics: LyricResult | None = None
    lyric_candidates: list[LyricResult] = field(default_factory=list)
    selection_note: str = ""
    original_meta: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class AppSettings:
    """User-configurable runtime preferences."""

    output_dir: str = field(default_factory=lambda: str(Path.cwd() / "output"))
    strict_24bit_only: bool = False
    gd_source_mode: str = "auto"  # "auto" | "joox" | "netease" | "custom"
    gd_custom_sources: list[str] = field(default_factory=lambda: ["joox", "netease"])
    gd_audio_br: int = 999  # 999 | 740 | 320 | 192 | 128
    gd_probe_mode: str = "smart"  # "smart" | "all" | "selected_only"
    lyrics_style: LyricsStyle = LyricsStyle.ENHANCED_LRC
    lrc_ms_digits: int = 3
    include_translation_lyrics: bool = False
    gd_min_interval_sec: float = 1.2
    local_overwrite_in_place: bool = False
    preserve_original_cover: bool = False
    theme_mode: str = "system"  # "system" | "light" | "dark"
    adaptive_accent: bool = True
    theme_preset: str = "default"  # "default" | "oled" | "graphite" | "midnight_blue" | "nord" | "warm_light"
    accent_color: str = ""  # "" = follow preset default, or "#RRGGBB"
    file_conflict_policy: FileConflictPolicy = FileConflictPolicy.OVERWRITE
    close_behavior: CloseBehavior = CloseBehavior.ASK
    minimize_to_tray: bool = False
    notify_on_complete: bool = True
    sidebar_visible: bool = True
    export_sidecar_lrc: bool = False
    filename_template: str = "{artist} - {title}"
    auto_open_output_on_complete: bool = False
    ui_font_size: int = 12
    window_width: int = 1280
    window_height: int = 820
    window_maximized: bool = False
    inspector_width: int = 520
    search_history: list[str] = field(default_factory=list)
    github_repo: str = ""
    check_update_on_startup: bool = True
    skipped_update_version: str = ""

    @property
    def effective_strict_24bit(self) -> bool:
        """True only when 24-bit guard is enabled and target GD quality is 24-bit lossless (999)."""
        return bool(self.strict_24bit_only and self.gd_audio_br == 999)
