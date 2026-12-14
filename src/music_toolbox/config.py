"""Settings persistence for Music Toolbox."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .io_utils import atomic_write_json
from .models import (
    GD_VALID_BRS,
    AppSettings,
    CloseBehavior,
    FileConflictPolicy,
    LyricsStyle,
)

SETTINGS_SCHEMA_VERSION = 2
VALID_THEME_PRESETS = ("default", "oled", "nord")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_GITHUB_URL_RE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", re.IGNORECASE)
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

CACHE_DIR_NAME = "cache"
CACHE_UI_ICONS_DIR_NAME = "ui_icons"
CACHE_UPDATES_DIR_NAME = "updates"
CACHE_PREVIEW_DIR_NAME = "preview"
CACHE_LDDC_DIR_NAME = "lddc"
CACHE_UPDATE_CACHE_NAME = "update_cache.json"
CACHE_RATE_LIMIT_NAME = "rate_limit.json"
UPDATE_LOG_NAME = "update.log"

TEMP_UI_ICONS_DIR_NAME = "music_toolbox_ui_icons"
TEMP_UPDATES_DIR_NAME = "music_toolbox_updates"
TEMP_PREVIEW_DIR_NAME = "music_toolbox_preview_cache"
TEMP_UPDATE_STAGING_PREFIX = "mtb_update_"
TEMP_UPDATE_LOG_NAME = "music_toolbox_update.log"
TEMP_UPDATE_CACHE_NAME = "music_toolbox_update_cache.json"
TEMP_RATE_LIMIT_NAME = "music_toolbox_rate_limit.json"
_WRITABLE_CACHE_ROOTS: dict[str, bool] = {}


def get_temp_path(*parts: str, temp_root: Path | None = None) -> Path:
    """Resolve a unified temporary file or folder path under the system temp directory."""
    base = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    return base.joinpath(*parts)


def _is_writable_cache_dir(candidate: Path) -> bool:
    key = str(candidate)
    cached = _WRITABLE_CACHE_ROOTS.get(key)
    if cached is not None and candidate.is_dir():
        return cached
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / ".mtb_write_probe"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        _WRITABLE_CACHE_ROOTS[key] = True
        return True
    except OSError:
        _WRITABLE_CACHE_ROOTS[key] = False
        return False


def _is_portable_cache_writable(app_root: Path) -> bool:
    """Check whether `<app_root>/cache` is writable without creating `cache/` unnecessarily."""
    candidate = app_root / CACHE_DIR_NAME
    cached = _WRITABLE_CACHE_ROOTS.get(str(candidate))
    if cached is not None and candidate.is_dir():
        return cached
    probe_parent = candidate if candidate.is_dir() else app_root
    try:
        probe = probe_parent / ".mtb_write_probe"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_cache_root(*, app_root: Path | None = None, temp_root: Path | None = None) -> Path:
    """Return portable `<app_root>/cache` when writable, falling back to `%TEMP%/music_toolbox_cache`."""
    root = app_root if app_root is not None else get_app_root()
    candidate = root / CACHE_DIR_NAME
    if _is_writable_cache_dir(candidate):
        return candidate
    fallback = get_temp_path("music_toolbox_cache", temp_root=temp_root)
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def get_cache_path(*parts: str, app_root: Path | None = None, temp_root: Path | None = None) -> Path:
    """Resolve a portable cache file or directory path inside `<app_root>/cache` (with read-only fallback)."""
    return get_cache_root(app_root=app_root, temp_root=temp_root).joinpath(*parts)


def normalize_github_repo(raw: Any) -> str:
    """Normalize an `owner/repo` slug or GitHub repository URL into `owner/repo`, else `""`."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    m = _GITHUB_URL_RE.search(cleaned)
    if m:
        cleaned = m.group(1)
    cleaned = cleaned.removesuffix(".git").strip("/")
    return cleaned if _REPO_NAME_RE.fullmatch(cleaned) else ""


def get_app_root() -> Path:
    """Return the portable application root directory (exe folder when frozen, repo root otherwise)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def get_resource_path(rel_path: str) -> Path:
    """Resolve a bundled read-only resource path for both frozen and source runs."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / rel_path
    return get_app_root() / rel_path


def resolve_app_icon_path() -> Path | None:
    """Return the primary bundled application icon path (`.ico` preferred, `.png` fallback)."""
    for rel in ("packaging/icon.ico", "docs/images/icon.png"):
        candidate = get_resource_path(rel)
        if candidate.is_file():
            return candidate
    return None


def _parse_lyrics_style(raw: Any) -> LyricsStyle:
    if isinstance(raw, LyricsStyle):
        return raw
    if isinstance(raw, str):
        for style in LyricsStyle:
            if style.value == raw or style.name == raw:
                return style
    return LyricsStyle.LINE_LRC


def _parse_theme_mode(raw: Any) -> str:
    if isinstance(raw, str) and raw in ("system", "light", "dark"):
        return raw
    return "system"


def _parse_theme_preset(raw: Any) -> str:
    if isinstance(raw, str) and raw in VALID_THEME_PRESETS:
        return raw
    return "default"


def _parse_accent_color(raw: Any) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip()
        if _HEX_COLOR_RE.fullmatch(cleaned):
            return cleaned.upper()
    return ""


def _parse_conflict_policy(raw: Any) -> FileConflictPolicy:
    if isinstance(raw, FileConflictPolicy):
        return raw
    if isinstance(raw, str):
        for pol in FileConflictPolicy:
            if pol.value == raw or pol.name == raw:
                return pol
    return FileConflictPolicy.OVERWRITE


def _parse_close_behavior(raw: Any) -> CloseBehavior:
    if isinstance(raw, CloseBehavior):
        return raw
    if isinstance(raw, str):
        for cb in CloseBehavior:
            if cb.value == raw or cb.name == raw:
                return cb
    return CloseBehavior.ASK


def _parse_filename_template(raw: Any) -> str:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return "{title}"


def _parse_ui_font_size(raw: Any) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 12
    return 14 if val == 14 else 12


def _parse_int_clamped(raw: Any, default: int, *, low: int, high: int) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


SEARCH_HISTORY_LIMIT = 15


def _parse_gd_source_mode(raw: Any) -> str:
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("auto", "joox", "netease"):
            return cleaned
    return "auto"


def _parse_gd_audio_br(raw: Any) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 999
    return val if val in GD_VALID_BRS else 999


def _parse_gd_probe_mode(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    return val if val in ("smart", "all", "selected_only") else "smart"


def _parse_search_history(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= SEARCH_HISTORY_LIMIT:
            break
    return out


def settings_to_dict(settings: AppSettings, *, app_root: Path | None = None) -> dict[str, Any]:
    """Serialize AppSettings into JSON-compatible primitives."""
    close_behavior = _parse_close_behavior(settings.close_behavior)

    out_dir_str = settings.output_dir
    if app_root is not None and out_dir_str:
        try:
            if Path(out_dir_str).resolve() == (app_root / "output").resolve():
                out_dir_str = "output"
        except Exception:
            pass

    gd_audio_br = _parse_gd_audio_br(settings.gd_audio_br)
    strict_24bit = bool(settings.strict_24bit_only) and gd_audio_br == 999

    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "output_dir": out_dir_str,
        "strict_24bit_only": strict_24bit,
        "gd_source_mode": _parse_gd_source_mode(settings.gd_source_mode),
        "gd_audio_br": gd_audio_br,
        "gd_probe_mode": _parse_gd_probe_mode(settings.gd_probe_mode),
        "lyrics_style": settings.lyrics_style.value,
        "lrc_ms_digits": 2 if settings.lrc_ms_digits == 2 else 3,
        "include_translation_lyrics": bool(settings.include_translation_lyrics),
        "gd_min_interval_sec": max(0.2, float(settings.gd_min_interval_sec)),
        "local_overwrite_in_place": bool(settings.local_overwrite_in_place),
        "preserve_original_cover": bool(settings.preserve_original_cover),
        "theme_mode": _parse_theme_mode(settings.theme_mode),
        "adaptive_accent": bool(settings.adaptive_accent),
        "theme_preset": _parse_theme_preset(settings.theme_preset),
        "accent_color": _parse_accent_color(settings.accent_color),
        "file_conflict_policy": _parse_conflict_policy(settings.file_conflict_policy).value,
        "close_behavior": close_behavior.value,
        "notify_on_complete": bool(settings.notify_on_complete),
        "sidebar_visible": bool(settings.sidebar_visible),
        "export_sidecar_lrc": bool(settings.export_sidecar_lrc),
        "filename_template": _parse_filename_template(settings.filename_template),
        "ui_font_size": _parse_ui_font_size(settings.ui_font_size),
        "window_width": _parse_int_clamped(settings.window_width, 1280, low=960, high=7680),
        "window_height": _parse_int_clamped(settings.window_height, 820, low=640, high=4320),
        "window_maximized": bool(settings.window_maximized),
        "inspector_width": _parse_int_clamped(settings.inspector_width, 520, low=420, high=1200),
        "search_history": _parse_search_history(settings.search_history),
        "github_repo": normalize_github_repo(settings.github_repo),
        "check_update_on_startup": bool(settings.check_update_on_startup),
        "skipped_update_version": str(settings.skipped_update_version or "").strip(),
    }


def migrate_settings_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Upgrade legacy settings payloads to ``SETTINGS_SCHEMA_VERSION`` without losing user fields."""
    migrated = dict(data)
    raw_ver = migrated.get("schema_version")
    version = raw_ver if isinstance(raw_ver, int) and raw_ver >= 0 else 0
    if version < 1:
        if "close_behavior" not in migrated and isinstance(migrated.get("minimize_to_tray"), bool):
            migrated["close_behavior"] = (
                CloseBehavior.MINIMIZE_TO_TRAY.value
                if migrated["minimize_to_tray"]
                else CloseBehavior.ASK.value
            )
    if version < 2:
        # Legacy <= v0.2.4 installs defaulted `check_update_on_startup` to False; enable once on upgrade
        # while respecting any explicit toggle made after migrating to schema v2.
        if migrated.get("check_update_on_startup") is not True:
            migrated["check_update_on_startup"] = True
    migrated["schema_version"] = SETTINGS_SCHEMA_VERSION
    return migrated


def load_settings(path: Path | None = None) -> AppSettings:
    """Load AppSettings from disk, falling back cleanly on missing or malformed fields."""
    root = get_app_root()
    target = path or (root / "settings.json")
    base_dir = target.parent if path is not None else root
    defaults = AppSettings(output_dir=str(base_dir / "output"))
    if not target.is_file():
        return defaults

    try:
        raw_text = target.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except Exception:
        return defaults

    if not isinstance(data, dict):
        return defaults

    data = migrate_settings_dict(data)

    raw_output_dir = data.get("output_dir")
    if not isinstance(raw_output_dir, str) or not raw_output_dir.strip():
        output_dir = defaults.output_dir
    else:
        cleaned_out = raw_output_dir.strip()
        out_path = Path(cleaned_out)
        output_dir = str((base_dir / out_path).resolve()) if not out_path.is_absolute() else cleaned_out

    def _bool_field(key: str, default: bool) -> bool:
        val = data.get(key)
        return val if isinstance(val, bool) else default

    lrc_ms_digits = data.get("lrc_ms_digits")
    if lrc_ms_digits not in (2, 3):
        lrc_ms_digits = defaults.lrc_ms_digits

    gd_interval = data.get("gd_min_interval_sec")
    try:
        gd_interval_val = max(0.2, float(gd_interval)) if gd_interval is not None else defaults.gd_min_interval_sec
    except (TypeError, ValueError):
        gd_interval_val = defaults.gd_min_interval_sec

    skipped_ver = data.get("skipped_update_version")
    skipped_ver_str = skipped_ver.strip() if isinstance(skipped_ver, str) else ""

    if "close_behavior" in data:
        close_behavior = _parse_close_behavior(data.get("close_behavior"))
    elif _bool_field("minimize_to_tray", False):
        close_behavior = CloseBehavior.MINIMIZE_TO_TRAY
    else:
        close_behavior = CloseBehavior.ASK

    gd_audio_br = _parse_gd_audio_br(data.get("gd_audio_br"))
    strict_24bit = _bool_field("strict_24bit_only", defaults.strict_24bit_only) and gd_audio_br == 999

    return AppSettings(
        output_dir=output_dir,
        strict_24bit_only=strict_24bit,
        gd_source_mode=_parse_gd_source_mode(data.get("gd_source_mode")),
        gd_audio_br=gd_audio_br,
        gd_probe_mode=_parse_gd_probe_mode(data.get("gd_probe_mode")),
        lyrics_style=_parse_lyrics_style(data.get("lyrics_style")),
        lrc_ms_digits=lrc_ms_digits,
        include_translation_lyrics=_bool_field(
            "include_translation_lyrics", defaults.include_translation_lyrics
        ),
        gd_min_interval_sec=gd_interval_val,
        local_overwrite_in_place=_bool_field("local_overwrite_in_place", defaults.local_overwrite_in_place),
        preserve_original_cover=_bool_field("preserve_original_cover", defaults.preserve_original_cover),
        theme_mode=_parse_theme_mode(data.get("theme_mode")),
        adaptive_accent=_bool_field("adaptive_accent", defaults.adaptive_accent),
        theme_preset=_parse_theme_preset(data.get("theme_preset")),
        accent_color=_parse_accent_color(data.get("accent_color")),
        file_conflict_policy=_parse_conflict_policy(data.get("file_conflict_policy")),
        close_behavior=close_behavior,
        notify_on_complete=_bool_field("notify_on_complete", defaults.notify_on_complete),
        sidebar_visible=_bool_field("sidebar_visible", defaults.sidebar_visible),
        export_sidecar_lrc=_bool_field("export_sidecar_lrc", defaults.export_sidecar_lrc),
        filename_template=_parse_filename_template(data.get("filename_template")),
        ui_font_size=_parse_ui_font_size(data.get("ui_font_size")),
        window_width=_parse_int_clamped(data.get("window_width"), defaults.window_width, low=960, high=7680),
        window_height=_parse_int_clamped(data.get("window_height"), defaults.window_height, low=640, high=4320),
        window_maximized=_bool_field("window_maximized", defaults.window_maximized),
        inspector_width=_parse_int_clamped(data.get("inspector_width"), defaults.inspector_width, low=420, high=1200),
        search_history=_parse_search_history(data.get("search_history")),
        github_repo=normalize_github_repo(data.get("github_repo")),
        check_update_on_startup=_bool_field("check_update_on_startup", defaults.check_update_on_startup),
        skipped_update_version=skipped_ver_str,
    )


def save_settings(settings: AppSettings, path: Path | None = None, *, fsync: bool = False) -> Path:
    """Atomically persist AppSettings as UTF-8 JSON without blocking the UI thread on full disk fsync."""
    target = path or (get_app_root() / "settings.json")
    return atomic_write_json(
        target,
        settings_to_dict(settings, app_root=target.parent),
        prefix=".mtb_settings_",
        fsync=fsync,
    )


def _clear_directory_contents(directory: Path) -> tuple[int, int]:
    removed = 0
    freed = 0
    if not directory.is_dir():
        return 0, 0
    for entry in list(directory.iterdir()):
        try:
            if entry.is_file() or entry.is_symlink():
                size = entry.stat().st_size if entry.is_file() else 0
                entry.unlink(missing_ok=True)
                removed += 1
                freed += size
            elif entry.is_dir():
                sub_files = [p for p in entry.rglob("*") if p.is_file()]
                sub_bytes = sum(p.stat().st_size for p in sub_files)
                shutil.rmtree(entry, ignore_errors=False)
                removed += max(1, len(sub_files))
                freed += sub_bytes
        except Exception:
            continue
    return removed, freed


def _clear_legacy_appdata_lddc() -> tuple[int, int]:
    """Remove legacy AppData LDDC cache/logs created by older versions, skipping standalone LDDC installs."""
    if sys.platform != "win32":
        return 0, 0

    removed = 0
    freed = 0
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    roaming_app = os.environ.get("APPDATA", "").strip()
    local_lddc = Path(local_app) / "LDDC" if local_app else None
    roaming_lddc = Path(roaming_app) / "LDDC" if roaming_app else None

    # Never touch AppData\*\LDDC if the user has an independent standalone LDDC GUI installation
    if (local_lddc is not None and (local_lddc / "info.json").is_file()) or (
        roaming_lddc is not None and (roaming_lddc / "config.json").is_file()
    ):
        return 0, 0

    for root_dir in (local_lddc, roaming_lddc):
        if root_dir is None or not root_dir.is_dir():
            continue
        rem, fr = _clear_directory_contents(root_dir)
        removed += rem
        freed += fr
        try:
            if not any(root_dir.iterdir()):
                root_dir.rmdir()
        except OSError:
            pass
    return removed, freed


def _dir_latest_mtime(directory: Path) -> float:
    """Return the most recent mtime among a directory and its immediate children."""
    latest = directory.stat().st_mtime
    try:
        for child in directory.iterdir():
            try:
                latest = max(latest, child.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return latest


def _clear_legacy_temp_artifacts(
    base_tmp: Path,
    *,
    include_fallback_cache: bool,
    min_staging_age_sec: float = 0.0,
) -> tuple[int, int]:
    """Remove pre-portable `%TEMP%/music_toolbox_*` artifacts and aged `mtb_update_*` staging dirs."""
    removed_total = 0
    freed_total = 0
    dirs_to_clear: tuple[str, ...] = (
        TEMP_UI_ICONS_DIR_NAME,
        TEMP_UPDATES_DIR_NAME,
        TEMP_PREVIEW_DIR_NAME,
        *(("music_toolbox_cache",) if include_fallback_cache else ()),
    )
    for sub in dirs_to_clear:
        sub_dir = base_tmp / sub
        rem, freed = _clear_directory_contents(sub_dir)
        removed_total += rem
        freed_total += freed
        if sub_dir.is_dir():
            try:
                if not any(sub_dir.iterdir()):
                    sub_dir.rmdir()
            except OSError:
                pass

    if base_tmp.is_dir():
        now = time.time()
        for entry in list(base_tmp.glob(f"{TEMP_UPDATE_STAGING_PREFIX}*")):
            if not entry.is_dir():
                continue
            try:
                if min_staging_age_sec > 0.0 and (now - _dir_latest_mtime(entry)) < min_staging_age_sec:
                    continue
                sub_files = [p for p in entry.rglob("*") if p.is_file()]
                sub_bytes = sum(p.stat().st_size for p in sub_files)
                shutil.rmtree(entry, ignore_errors=False)
                removed_total += max(1, len(sub_files))
                freed_total += sub_bytes
            except Exception:
                continue
        for stale_name in (TEMP_UPDATE_LOG_NAME, TEMP_UPDATE_CACHE_NAME, TEMP_RATE_LIMIT_NAME):
            stale_file = base_tmp / stale_name
            if stale_file.is_file():
                try:
                    size = stale_file.stat().st_size
                    stale_file.unlink(missing_ok=True)
                    removed_total += 1
                    freed_total += size
                except Exception:
                    pass

    return removed_total, freed_total


def cleanup_legacy_external_caches(
    *,
    app_root: Path | None = None,
    temp_root: Path | None = None,
    min_staging_age_sec: float = 300.0,
) -> tuple[int, int]:
    """Automatically sweep pre-v0.5.4 `%TEMP%` and `AppData\\*\\LDDC` residue once portable cache is active.

    Skips cleanup when `<app_root>` is read-only (fallback mode) and leaves recent `mtb_update_*`
    staging directories (< `min_staging_age_sec`) untouched so active updates never race.
    """
    root = app_root if app_root is not None else get_app_root()
    if not _is_portable_cache_writable(root):
        return 0, 0

    base_tmp = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    removed_total, freed_total = _clear_legacy_temp_artifacts(
        base_tmp,
        include_fallback_cache=False,
        min_staging_age_sec=max(0.0, float(min_staging_age_sec)),
    )
    try:
        rem, freed = _clear_legacy_appdata_lddc()
        removed_total += rem
        freed_total += freed
    except Exception:
        pass
    return removed_total, freed_total


def clear_app_caches(
    *,
    app_root: Path | None = None,
    temp_root: Path | None = None,
    include_lddc: bool = True,
    include_legacy_temp: bool = True,
) -> tuple[int, int]:
    """Remove portable cache artifacts, optional LDDC cache, and legacy temp/AppData leftovers."""
    removed_total = 0
    freed_total = 0

    # 1. Portable <app_root>/cache (skipped when caller isolates temp_root-only in tests)
    clean_portable = app_root is not None or temp_root is None
    if clean_portable:
        target_root = app_root if app_root is not None else get_app_root()
        if include_lddc:
            try:
                if "LDDC.common.data.cache" in sys.modules:
                    lddc_cache_mod = sys.modules["LDDC.common.data.cache"]
                    lddc_cache = getattr(lddc_cache_mod, "cache", None)
                    if lddc_cache is not None:
                        lddc_cache.clear()
                        lddc_cache.close()
            except Exception:
                pass
        portable_cache = target_root / CACHE_DIR_NAME
        if portable_cache.is_dir():
            rem, freed = _clear_directory_contents(portable_cache)
            removed_total += rem
            freed_total += freed
            try:
                if not any(portable_cache.iterdir()):
                    portable_cache.rmdir()
            except OSError:
                pass
        upd_log = target_root / "logs" / UPDATE_LOG_NAME
        if upd_log.is_file():
            try:
                sz = upd_log.stat().st_size
                upd_log.unlink(missing_ok=True)
                removed_total += 1
                freed_total += sz
            except OSError:
                pass

    # 2. Legacy %TEMP% artifacts (and explicit temp_root in tests)
    if include_legacy_temp or temp_root is not None:
        base_tmp = temp_root if temp_root is not None else Path(tempfile.gettempdir())
        rem, freed = _clear_legacy_temp_artifacts(
            base_tmp,
            include_fallback_cache=True,
            min_staging_age_sec=0.0,
        )
        removed_total += rem
        freed_total += freed

    # 3. Legacy AppData\*\LDDC residue from versions before portable LDDC isolation
    if include_lddc and clean_portable:
        try:
            rem, freed = _clear_legacy_appdata_lddc()
            removed_total += rem
            freed_total += freed
        except Exception:
            pass

    return removed_total, freed_total
