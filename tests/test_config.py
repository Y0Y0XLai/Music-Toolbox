"""Tests for portable path resolution and frozen settings persistence."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from music_toolbox import app as app_mod
from music_toolbox import config
from music_toolbox.models import LyricsStyle


def test_get_app_root_source_mode_and_frozen_portable_mode(tmp_path: Path, monkeypatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    assert config.get_app_root() == repo_root

    portable_dir = tmp_path / "MusicToolboxPortable"
    portable_dir.mkdir(parents=True)
    fake_exe = portable_dir / "MusicToolbox.exe"
    fake_meipass = portable_dir / "_internal"
    (fake_meipass / "packaging").mkdir(parents=True)
    icon_file = fake_meipass / "packaging" / "icon.ico"
    icon_file.write_bytes(b"ICO")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)

    assert config.get_app_root() == portable_dir
    assert config.get_resource_path("packaging/icon.ico") == icon_file

    loaded_default = config.load_settings()
    assert loaded_default.output_dir == str(portable_dir / "output")

    loaded_default.lyrics_style = LyricsStyle.PLAIN_TEXT
    saved_path = config.save_settings(loaded_default)
    assert saved_path == portable_dir / "settings.json"
    assert saved_path.is_file()

    reloaded = config.load_settings()
    assert reloaded.lyrics_style == LyricsStyle.PLAIN_TEXT
    assert reloaded.output_dir == str(portable_dir / "output")

    # Default portable output path is serialized relatively so relocating the folder follows automatically
    raw_saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert raw_saved["output_dir"] == "output"

    relocated_dir = tmp_path / "MovedElsewhere" / "MusicToolbox"
    relocated_dir.mkdir(parents=True)
    (relocated_dir / "settings.json").write_text(saved_path.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(relocated_dir / "MusicToolbox.exe"))
    after_move = config.load_settings()
    assert after_move.output_dir == str(relocated_dir / "output")

    # Explicit external output_dir remains absolute across folder moves
    custom_out = tmp_path / "ExternalMusicLibrary"
    after_move.output_dir = str(custom_out)
    config.save_settings(after_move)
    relocated_dir_2 = tmp_path / "ThirdLocation" / "MusicToolbox"
    relocated_dir_2.mkdir(parents=True)
    (relocated_dir_2 / "settings.json").write_text(
        (relocated_dir / "settings.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "executable", str(relocated_dir_2 / "MusicToolbox.exe"))
    assert config.load_settings().output_dir == str(custom_out)


def test_app_smoke_test_flag_writes_report(tmp_path: Path) -> None:
    report = tmp_path / "smoke.json"
    rc = app_mod.main(["--smoke-test", "--smoke-test-report", str(report)])
    assert rc == 0
    assert report.is_file()
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["certifi_exists"] is True


def test_portable_cache_paths_readonly_fallback_cleanup_and_stale_update_backups(
    tmp_path: Path, monkeypatch
) -> None:
    from music_toolbox.updater import cleanup_stale_update_backups

    app_dir = tmp_path / "PortableApp"
    app_dir.mkdir(parents=True)
    legacy_tmp = tmp_path / "LegacyTmp"
    legacy_tmp.mkdir(parents=True)

    # 1. Writable portable directory stores all caches inside <app_root>/cache
    icons_dir = config.get_cache_path(config.CACHE_UI_ICONS_DIR_NAME, app_root=app_dir, temp_root=legacy_tmp)
    assert icons_dir == app_dir / "cache" / "ui_icons"
    icons_dir.mkdir(parents=True, exist_ok=True)
    (icons_dir / "check_FFFFFF.png").write_bytes(b"PNG")
    (app_dir / "cache" / config.CACHE_RATE_LIMIT_NAME).write_text("{}", encoding="utf-8")
    (app_dir / "logs").mkdir(parents=True, exist_ok=True)
    (app_dir / "logs" / config.UPDATE_LOG_NAME).write_text("old update err", encoding="utf-8")
    (app_dir / "settings.json").write_text("{}", encoding="utf-8")
    (app_dir / "output").mkdir(parents=True, exist_ok=True)
    (app_dir / "output" / "keep.flac").write_bytes(b"AUDIO")

    # Legacy %TEMP% and legacy AppData\LDDC files
    (legacy_tmp / config.TEMP_RATE_LIMIT_NAME).write_text("{}", encoding="utf-8")
    fake_local = tmp_path / "FakeLocalAppData"
    fake_roaming = tmp_path / "FakeRoamingAppData"
    (fake_local / "LDDC" / "Cache").mkdir(parents=True, exist_ok=True)
    (fake_local / "LDDC" / "Cache" / "cache.db").write_bytes(b"SQLITE")
    (fake_roaming / "LDDC").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setenv("APPDATA", str(fake_roaming))

    removed, freed = config.clear_app_caches(app_root=app_dir, temp_root=legacy_tmp, include_lddc=True)
    assert removed >= 4 and freed > 0
    assert not (app_dir / "cache").exists()
    assert not (app_dir / "logs" / config.UPDATE_LOG_NAME).exists()
    assert not (legacy_tmp / config.TEMP_RATE_LIMIT_NAME).exists()
    assert not (fake_local / "LDDC").exists()
    assert not (fake_roaming / "LDDC").exists()
    # User files remain completely untouched
    assert (app_dir / "settings.json").is_file()
    assert (app_dir / "output" / "keep.flac").is_file()

    # 2. Standalone LDDC GUI installation (has info.json) in AppData is never deleted
    (fake_local / "LDDC" / "Cache").mkdir(parents=True, exist_ok=True)
    (fake_local / "LDDC" / "info.json").write_text('{"version":"0.9"}', encoding="utf-8")
    (fake_local / "LDDC" / "Cache" / "cache.db").write_bytes(b"KEEP")
    config.clear_app_caches(app_root=app_dir, temp_root=legacy_tmp, include_lddc=True)
    assert (fake_local / "LDDC" / "Cache" / "cache.db").is_file()

    # 3. Read-only app_root falls back cleanly to temp_root/music_toolbox_cache
    ro_dir = tmp_path / "ReadOnlyProgramFiles"
    ro_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "_is_writable_cache_dir", lambda _p: False)
    fb_path = config.get_cache_path("ui_icons", app_root=ro_dir, temp_root=legacy_tmp)
    assert fb_path == legacy_tmp / "music_toolbox_cache" / "ui_icons"

    # 4. Stale interrupted-update backups (*.__mtb_old) are cleaned on startup without touching real dirs
    stale_dir = app_dir / "_internal.__mtb_old"
    stale_dir.mkdir(parents=True)
    (stale_dir / "old.dll").write_bytes(b"OLD")
    assert cleanup_stale_update_backups(app_root=app_dir) == 1
    assert not stale_dir.exists()
    assert (app_dir / "output" / "keep.flac").is_file()


def test_cleanup_legacy_external_caches_respects_age_readonly_and_standalone_lddc(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    import time

    app_dir = tmp_path / "PortableApp"
    app_dir.mkdir(parents=True)
    legacy_tmp = tmp_path / "LegacyTmp"
    legacy_tmp.mkdir(parents=True)

    # Pre-v0.5.4 %TEMP% files/dirs
    (legacy_tmp / config.TEMP_UI_ICONS_DIR_NAME).mkdir()
    (legacy_tmp / config.TEMP_UI_ICONS_DIR_NAME / "a.png").write_bytes(b"PNG")
    (legacy_tmp / config.TEMP_PREVIEW_DIR_NAME).mkdir()
    (legacy_tmp / config.TEMP_PREVIEW_DIR_NAME / "p.flac").write_bytes(b"AUDIO")
    (legacy_tmp / config.TEMP_UPDATES_DIR_NAME).mkdir()
    (legacy_tmp / config.TEMP_UPDATES_DIR_NAME / "old.zip").write_bytes(b"ZIP")
    (legacy_tmp / config.TEMP_RATE_LIMIT_NAME).write_text("{}", encoding="utf-8")
    (legacy_tmp / config.TEMP_UPDATE_CACHE_NAME).write_text("{}", encoding="utf-8")
    (legacy_tmp / config.TEMP_UPDATE_LOG_NAME).write_text("log", encoding="utf-8")

    # Fallback cache dir is NOT swept by passive startup cleanup
    (legacy_tmp / "music_toolbox_cache").mkdir()
    (legacy_tmp / "music_toolbox_cache" / "keep.bin").write_bytes(b"KEEP")

    # Aged (>5 min) vs fresh (<5 min) mtb_update_* staging dirs
    old_staging = legacy_tmp / f"{config.TEMP_UPDATE_STAGING_PREFIX}old"
    old_staging.mkdir()
    old_file = old_staging / "mtb_apply_update.ps1"
    old_file.write_text("# old", encoding="utf-8")
    ten_min_ago = time.time() - 600.0
    os.utime(old_file, (ten_min_ago, ten_min_ago))
    os.utime(old_staging, (ten_min_ago, ten_min_ago))

    fresh_staging = legacy_tmp / f"{config.TEMP_UPDATE_STAGING_PREFIX}fresh"
    fresh_staging.mkdir()
    (fresh_staging / "mtb_apply_update.ps1").write_text("# active", encoding="utf-8")

    # Legacy AppData\LDDC (no info.json / config.json -> safe to clean)
    fake_local = tmp_path / "FakeLocal"
    fake_roaming = tmp_path / "FakeRoaming"
    (fake_local / "LDDC" / "Cache").mkdir(parents=True)
    (fake_local / "LDDC" / "Cache" / "cache.db").write_bytes(b"DB")
    (fake_roaming / "LDDC").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setenv("APPDATA", str(fake_roaming))

    # Read-only app_root must skip cleanup completely
    monkeypatch.setattr(config, "_is_portable_cache_writable", lambda _p: False)
    assert config.cleanup_legacy_external_caches(app_root=app_dir, temp_root=legacy_tmp) == (0, 0)
    assert (legacy_tmp / config.TEMP_RATE_LIMIT_NAME).is_file()

    # Writable portable app_root sweeps legacy external caches safely
    monkeypatch.setattr(config, "_is_portable_cache_writable", lambda _p: True)
    removed, freed = config.cleanup_legacy_external_caches(
        app_root=app_dir, temp_root=legacy_tmp, min_staging_age_sec=300.0
    )
    assert removed >= 7 and freed > 0
    assert not (legacy_tmp / config.TEMP_UI_ICONS_DIR_NAME).exists()
    assert not (legacy_tmp / config.TEMP_PREVIEW_DIR_NAME).exists()
    assert not (legacy_tmp / config.TEMP_UPDATES_DIR_NAME).exists()
    assert not (legacy_tmp / config.TEMP_RATE_LIMIT_NAME).exists()
    assert not (legacy_tmp / config.TEMP_UPDATE_CACHE_NAME).exists()
    assert not (legacy_tmp / config.TEMP_UPDATE_LOG_NAME).exists()
    assert not old_staging.exists()
    assert not (fake_local / "LDDC").exists()
    assert not (fake_roaming / "LDDC").exists()
    # Active staging dir and read-only fallback dir remain untouched
    assert fresh_staging.is_dir()
    assert (legacy_tmp / "music_toolbox_cache" / "keep.bin").is_file()

    # Standalone LDDC GUI install (config.json present) is never removed
    (fake_roaming / "LDDC").mkdir(parents=True)
    (fake_roaming / "LDDC" / "config.json").write_text("{}", encoding="utf-8")
    (fake_local / "LDDC" / "Cache").mkdir(parents=True)
    (fake_local / "LDDC" / "Cache" / "keep.db").write_bytes(b"KEEP")
    config.cleanup_legacy_external_caches(app_root=app_dir, temp_root=legacy_tmp)
    assert (fake_local / "LDDC" / "Cache" / "keep.db").is_file()


def test_close_behavior_defaults_to_ask_and_preserves_existing_user_choice_on_upgrade(tmp_path: Path) -> None:
    from music_toolbox.models import CloseBehavior

    # 1. Fresh install (missing settings.json) defaults to CloseBehavior.ASK ("每次詢問")
    fresh_path = tmp_path / "fresh_settings.json"
    fresh = config.load_settings(path=fresh_path)
    assert fresh.close_behavior == CloseBehavior.ASK

    # 2. Upgrading existing user settings preserves explicit minimize_to_tray / exit choice untouched
    for kept in (CloseBehavior.MINIMIZE_TO_TRAY, CloseBehavior.EXIT, CloseBehavior.ASK):
        p = tmp_path / f"upgrade_{kept.value}.json"
        p.write_text(
            json.dumps({"schema_version": 1, "close_behavior": kept.value}, ensure_ascii=False),
            encoding="utf-8",
        )
        loaded = config.load_settings(path=p)
        assert loaded.close_behavior == kept
