"""Tests for FluxDown-inspired Scheme 2 features: conflict policy, task persistence, presets, and UI."""

from __future__ import annotations

import ast
import builtins
import os
import re
import struct
import symtable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QSize, Qt
from PySide6.QtGui import QImage, QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from music_toolbox.config import get_resource_path, load_settings, save_settings
from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.models import (
    AppSettings,
    AudioQualityInfo,
    BatchItem,
    CloseBehavior,
    CoverArt,
    FileConflictPolicy,
    GDQueueItem,
    GDTrack,
    TrackBundle,
)
from music_toolbox.lyrics_service import parse_line_timestamp_sec
from music_toolbox.pipeline import (
    MusicPipeline,
    OutputSkippedError,
    SpeedTracker,
    format_output_relative_path,
    resolve_output_conflict,
)
from music_toolbox.formatting import format_bytes, format_speed
from music_toolbox.tagger import verify_embedded_file
from music_toolbox.task_store import load_task_queue, save_task_queue
from music_toolbox.ui.dialogs import CloseConfirmDialog, CoverLightboxDialog
from music_toolbox.ui.icons import load_rounded_icon_pixmap, make_icon, make_pixmap
from music_toolbox.ui.main_window import NAV_COLLAPSED_WIDTH, NAV_EXPANDED_WIDTH, MainWindow
from music_toolbox.updater import APP_VERSION
from music_toolbox.ui.settings_dialog import SettingsDialog
from music_toolbox.ui.theme import (
    ACCENT_COLOR_OPTIONS,
    THEME_PRESET_OPTIONS,
    UNIFIED_THEME_OPTIONS,
    build_app_qss,
    build_qt_palette,
    resolve_is_dark,
    resolve_theme_palette,
    settings_from_theme_id,
    theme_id_from_settings,
    theme_label_for_settings,
)
from music_toolbox.ui.widgets import CommandPaletteDialog, FluxSearchBox, PaletteCommand, ToggleSwitch


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _write_minimal_flac(path: Path) -> None:
    si = bytearray(34)
    si[0:4] = struct.pack(">HH", 4096, 4096)
    val = (48000 << 44) | ((2 - 1) << 41) | ((24 - 1) << 36) | 480000
    si[10:18] = val.to_bytes(8, "big")
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(si))


def _dummy_cover() -> CoverArt:
    data = make_solid_image_bytes(200, 200, (90, 60, 200), fmt="JPEG")
    return CoverArt(data=data, mime="image/jpeg", width=200, height=200)


def test_speed_tracker_and_formatters() -> None:
    st = SpeedTracker()
    assert st.update(0, now=10.0) == 0.0
    assert st.update(1024, now=10.01) == 0.0  # dt < 0.05 ignored
    bps = st.update(2 * 1024 * 1024, now=11.0)
    assert bps > 1_000_000
    assert "MB/s" in format_speed(bps)
    assert format_speed(0.0) == "0 B/s"
    assert format_speed(512.0) == "512 B/s"
    assert format_speed(4096.0) == "4 KB/s"
    assert format_bytes(1536) == "1.5 KB"
    assert format_bytes(5 * 1024 * 1024) == "5.0 MB"


def test_file_conflict_policy_single_and_batch(tmp_path: Path, monkeypatch) -> None:
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    existing = out_dir / "Artist - Song.flac"
    _write_minimal_flac(existing)

    # Direct helper checks
    p_ovr, skip_ovr = resolve_output_conflict(existing, FileConflictPolicy.OVERWRITE)
    assert p_ovr == existing and skip_ovr is False

    p_skip, skip_flag = resolve_output_conflict(existing, FileConflictPolicy.SKIP)
    assert p_skip is None and skip_flag is True

    p_ren, skip_ren = resolve_output_conflict(existing, FileConflictPolicy.RENAME)
    assert p_ren == out_dir / "Artist - Song (2).flac" and skip_ren is False

    # export_bundle respects SKIP and RENAME in local non-overwrite copy mode
    src = tmp_path / "source.flac"
    _write_minimal_flac(src)
    t = GDTrack(id="1", name="Song", artists=["Artist"], album="Alb", pic_id="", lyric_id="", source="netease")
    bundle = TrackBundle(selected_track=t, local_audio_path=src)

    pipe_skip = MusicPipeline(
        settings=AppSettings(
            output_dir=str(out_dir),
            local_overwrite_in_place=False,
            file_conflict_policy=FileConflictPolicy.SKIP,
            gd_min_interval_sec=0.0,
        )
    )
    try:
        with pytest.raises(OutputSkippedError):
            pipe_skip.export_bundle(bundle, title="Song", artist="Artist", album="Alb", lyrics="", cover=None)
    finally:
        pipe_skip.close()

    pipe_ren = MusicPipeline(
        settings=AppSettings(
            output_dir=str(out_dir),
            local_overwrite_in_place=False,
            file_conflict_policy=FileConflictPolicy.RENAME,
            gd_min_interval_sec=0.0,
        )
    )
    try:
        out_p = pipe_ren.export_bundle(bundle, title="Song", artist="Artist", album="Alb", lyrics="", cover=None)
        assert out_p == out_dir / "Artist - Song (2).flac"
        assert out_p.is_file()

        # Batch export with existing file under SKIP
        pipe_ren.settings.file_conflict_policy = FileConflictPolicy.SKIP
        batch_sub = out_dir / "MyFolder"
        batch_sub.mkdir()
        already = batch_sub / "Artist - Song.flac"
        _write_minimal_flac(already)
        item = BatchItem(
            audio_path=src,
            checked=True,
            bundle=bundle,
            edited_title="Song",
            edited_artist="Artist",
            edited_album="Alb",
            edited_cover=_dummy_cover(),
        )
        ok_b, fail_b, _ = pipe_ren.run_batch_export([item], folder_name="MyFolder")
        assert (ok_b, fail_b) == (1, 0)
        assert item.status.startswith("已跳過")
    finally:
        pipe_ren.close()


def test_task_store_persistence_and_stale_recovery(tmp_path: Path) -> None:
    tasks_file = tmp_path / "tasks.json"
    t1 = GDTrack(
        id="101",
        name="Track One",
        artists=["Artist A"],
        album="Album A",
        pic_id="p1",
        lyric_id="101",
        source="joox",
        quality=AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=48000, total_bytes=30_000_000),
    )
    t2 = GDTrack(id="102", name="Track Two", artists=["Artist B"], album="Album B", pic_id="p2", lyric_id="102", source="netease")

    items = [
        GDQueueItem(
            track=t1,
            candidates=[t1],
            status="處理中...",
            progress=42,
            downloaded_bytes=12_000_000,
            total_bytes=30_000_000,
            quality_text="24-bit FLAC · 48 kHz",
        ),
        GDQueueItem(
            track=t2,
            candidates=[t2],
            status="已完成",
            progress=100,
            output_path=tmp_path / "Artist B - Track Two.flac",
        ),
    ]
    save_task_queue(items, path=tasks_file)
    reloaded = load_task_queue(path=tasks_file)
    assert len(reloaded) == 2
    # Interrupted item resets cleanly to 待下載
    assert reloaded[0].status == "待下載"
    assert reloaded[0].progress == 0
    assert reloaded[0].quality_text == "24-bit FLAC · 48 kHz"
    # Completed item retains history metadata
    assert reloaded[1].status == "已完成"
    assert reloaded[1].progress == 100
    assert reloaded[1].output_path == tmp_path / "Artist B - Track Two.flac"

    # Malformed file degrades gracefully
    tasks_file.write_text("{corrupt", encoding="utf-8")
    assert load_task_queue(path=tasks_file) == []


def test_run_gd_queue_only_indices_and_speed_cb(tmp_path: Path, monkeypatch) -> None:
    t1 = GDTrack(id="1", name="DoneAlready", artists=["A"], album="", pic_id="", lyric_id="", source="joox")
    t2 = GDTrack(
        id="2",
        name="TargetTrack",
        artists=["B"],
        album="",
        pic_id="",
        lyric_id="",
        source="netease",
        quality=AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=48000, total_bytes=1000),
        audio_url="https://example.invalid/2.flac",
    )
    q = [GDQueueItem(track=t1, status="待下載"), GDQueueItem(track=t2, status="待下載")]

    pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out"), gd_min_interval_sec=0.0))
    try:
        monkeypatch.setattr(pipe, "prepare_gd_bundle", lambda track, cands, status_cb=None: TrackBundle(selected_track=track))

        def fake_export(bundle: TrackBundle, **kwargs) -> Path:
            prog_cb = kwargs.get("progress_cb")
            if prog_cb:
                prog_cb(500, 1000)
                prog_cb(1000, 1000)
            out = tmp_path / "out" / f"{bundle.selected_track.name}.flac"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"fLaC")
            return out

        monkeypatch.setattr(pipe, "export_bundle", fake_export)
        speeds: list[float] = []
        ok, failed = pipe.run_gd_queue_export(q, speed_cb=speeds.append, only_indices={1})
        assert (ok, failed) == (1, 0)
        assert q[0].status == "待下載"
        assert q[1].status == "已完成"
        assert q[1].progress == 100
        assert speeds and speeds[-1] == 0.0
    finally:
        pipe.close()


def test_theme_presets_and_settings_roundtrip(tmp_path: Path) -> None:
    assert [tid for tid, *_ in UNIFIED_THEME_OPTIONS] == ["system", "light", "dark", "oled", "nord"]
    assert [lbl for _tid, lbl, *_ in UNIFIED_THEME_OPTIONS] == ["System", "Light", "Dark", "OLED", "Nord"]
    assert all(lbl.isascii() for _hx, lbl in ACCENT_COLOR_OPTIONS)

    for key, _ in THEME_PRESET_OPTIONS:
        for dark_flag in (False, True):
            qss = build_app_qss(is_dark=dark_flag, preset=key)
            assert "#NavSidebar" in qss
            assert "#SettingsGroupCard" in qss
            assert "combobox-popup: 0;" in qss
            assert "QComboBox QLineEdit" in qss
            assert "QComboBox QAbstractItemView::item:selected:!active" in qss
            for prop in ("font-size", "border-radius"):
                for m in re.finditer(rf"{prop}\s*:\s*(\d+)px", qss):
                    val = int(m.group(1))
                    assert val % 4 == 0, f"{key} dark={dark_flag} {prop}: {val}px is not a multiple of 4"

    bat_path = Path(__file__).resolve().parents[1] / "run.bat"
    bat_text = bat_path.read_text(encoding="utf-8")
    assert "CreateNoWindow = $true" in bat_text
    assert 'start ""' not in bat_text

    assert resolve_is_dark("system", preset="oled") is True
    assert resolve_is_dark("system", preset="midnight_blue") is True
    assert resolve_is_dark("system", preset="warm_light") is False
    oled_pal = resolve_theme_palette(is_dark=True, preset="oled", accent_hex="#FFAAFF")
    assert oled_pal.bg == "#000000" and oled_pal.chrome == "#000000"
    qt_pal = build_qt_palette(oled_pal)
    assert (
        qt_pal.color(QPalette.ColorGroup.Inactive, QPalette.ColorRole.HighlightedText).name().upper() == "#09090B"
    )
    assert qt_pal.color(QPalette.ColorGroup.Inactive, QPalette.ColorRole.Text).name().upper() == "#F5F5F7"

    assert theme_id_from_settings("dark", "oled") == "oled"
    assert theme_id_from_settings("dark", "warm_light") == "dark"
    assert settings_from_theme_id("oled") == ("dark", "oled")
    assert settings_from_theme_id("nord") == ("dark", "nord")
    assert settings_from_theme_id("light") == ("light", "default")
    assert theme_label_for_settings("dark", "oled") == "OLED"

    cfg = tmp_path / "settings.json"
    orig = AppSettings(
        output_dir=str(tmp_path / "out"),
        theme_mode="dark",
        theme_preset="oled",
        accent_color="#af52de",
        file_conflict_policy=FileConflictPolicy.RENAME,
        close_behavior=CloseBehavior.MINIMIZE_TO_TRAY,
        minimize_to_tray=True,
        notify_on_complete=False,
        sidebar_visible=False,
        export_sidecar_lrc=True,
        filename_template="{artist}/{album}/{track} - {title}",
        auto_open_output_on_complete=True,
        ui_font_size=14,
        window_width=1440,
        window_height=900,
        window_maximized=True,
        inspector_width=560,
        search_history=["YOASOBI", "米津玄師"],
        github_repo="https://github.com/example/music-toolbox.git",
        check_update_on_startup=True,
        skipped_update_version="0.1.9",
    )
    save_settings(orig, path=cfg)
    loaded = load_settings(path=cfg)
    assert loaded.theme_mode == "dark"
    assert loaded.theme_preset == "oled"
    assert loaded.accent_color == "#AF52DE"
    assert loaded.file_conflict_policy == FileConflictPolicy.RENAME
    assert loaded.close_behavior == CloseBehavior.MINIMIZE_TO_TRAY
    assert loaded.minimize_to_tray is True
    assert loaded.notify_on_complete is False
    assert loaded.sidebar_visible is False
    assert loaded.export_sidecar_lrc is True
    assert loaded.filename_template == "{artist}/{album}/{track} - {title}"
    assert loaded.auto_open_output_on_complete is True
    assert loaded.ui_font_size == 14
    assert loaded.window_width == 1440 and loaded.window_height == 900
    assert loaded.window_maximized is True
    assert loaded.inspector_width == 560
    assert loaded.search_history == ["YOASOBI", "米津玄師"]
    assert loaded.github_repo == "example/music-toolbox"
    assert loaded.check_update_on_startup is True
    assert loaded.skipped_update_version == "0.1.9"

    # Invalid accent color falls back safely to "" & defaults close_behavior to ASK
    cfg.write_text('{"accent_color": "not-a-hex"}', encoding="utf-8")
    fallback_loaded = load_settings(path=cfg)
    assert fallback_loaded.accent_color == ""
    assert fallback_loaded.close_behavior == CloseBehavior.ASK
    assert fallback_loaded.minimize_to_tray is False

    # Legacy minimize_to_tray=True JSON migrates cleanly to CloseBehavior.MINIMIZE_TO_TRAY
    cfg.write_text('{"minimize_to_tray": true}', encoding="utf-8")
    migrated = load_settings(path=cfg)
    assert migrated.close_behavior == CloseBehavior.MINIMIZE_TO_TRAY
    assert migrated.minimize_to_tray is True

    # CloseBehavior.EXIT roundtrip
    save_settings(AppSettings(close_behavior=CloseBehavior.EXIT), path=cfg)
    exit_loaded = load_settings(path=cfg)
    assert exit_loaded.close_behavior == CloseBehavior.EXIT
    assert exit_loaded.minimize_to_tray is False


def test_filename_template_sidecar_lrc_and_advanced_tags(tmp_path: Path) -> None:
    rel = format_output_relative_path(
        "{artist}/{album}/{track} - {title}",
        title="Idol",
        artist="YOASOBI",
        album="THE BOOK 3",
        track_number="3",
        ext=".flac",
    )
    assert rel == Path("YOASOBI") / "THE BOOK 3" / "03 - Idol.flac"

    rel_empty_track = format_output_relative_path(
        "{artist}/{album}/{track} - {title}",
        title="Idol",
        artist="YOASOBI",
        album="",
        track_number="",
        ext=".flac",
    )
    assert rel_empty_track == Path("YOASOBI") / "Idol.flac"

    out_dir = tmp_path / "out"
    src = tmp_path / "src.flac"
    _write_minimal_flac(src)
    t = GDTrack(id="1", name="Idol", artists=["YOASOBI"], album="BOOK", pic_id="", lyric_id="", source="joox")
    bundle = TrackBundle(selected_track=t, local_audio_path=src)
    pipe = MusicPipeline(
        settings=AppSettings(
            output_dir=str(out_dir),
            local_overwrite_in_place=False,
            export_sidecar_lrc=True,
            filename_template="{artist}/{album}/{track} - {title}",
            gd_min_interval_sec=0.0,
        )
    )
    try:
        out_p = pipe.export_bundle(
            bundle,
            title="Idol",
            artist="YOASOBI",
            album="BOOK",
            lyrics="[00:01.000]Hello world\n",
            cover=_dummy_cover(),
            track_number="5",
            year="2024",
            album_artist="YOASOBI",
        )
        assert out_p == out_dir / "YOASOBI" / "BOOK" / "05 - Idol.flac"
        assert out_p.is_file()
        lrc_p = out_p.with_suffix(".lrc")
        assert lrc_p.is_file()
        assert "[00:01.000]Hello world" in lrc_p.read_text(encoding="utf-8")
        verified = verify_embedded_file(out_p)
        assert verified["track_number"] == "5"
        assert verified["year"] == "2024"
        assert verified["album_artist"] == "YOASOBI"
    finally:
        pipe.close()


def test_flux_ui_widgets_sidebar_queue_and_palette(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    assert not make_icon("search", "#3B82F6", 18).isNull()
    gear_img = make_pixmap("settings", "#FFFFFF", 16).toImage()
    search_img = make_pixmap("search", "#FFFFFF", 16).toImage()
    assert gear_img != search_img

    icon_file = get_resource_path("packaging/icon.ico")
    assert icon_file.is_file()
    rounded_pm = load_rounded_icon_pixmap(icon_file, size=24, radius=6)
    assert not rounded_pm.isNull()
    assert rounded_pm.devicePixelRatio() == 2.0
    assert rounded_pm.width() == 48 and rounded_pm.height() == 48
    rounded_rgba = rounded_pm.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    assert rounded_rgba.pixelColor(0, 0).alpha() == 0
    assert rounded_rgba.pixelColor(24, 24).alpha() > 200

    sw = ToggleSwitch()
    assert sw.isChecked() is False
    sw.click()
    assert sw.isChecked() is True
    sw.set_theme_colors(accent_hex="#23C4F8", is_dark=True)

    settings = AppSettings(output_dir=str(tmp_path / "out"), theme_preset="graphite")
    win = MainWindow(
        settings=settings,
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    win.show()
    app.processEvents()

    # Full-height collapsible sidebar + right-hand top toolbar + static brand header (no dropdown menu) + zero right-pane jump
    assert win.windowTitle() == "Music Toolbox"
    assert not hasattr(win, "app_menu_btn")
    assert not hasattr(win, "_build_app_menu")
    assert not hasattr(win, "theme_btn")
    assert win.nav_sidebar.width() == NAV_EXPANDED_WIDTH
    assert win.nav_sidebar.mapTo(win, QPoint(0, 0)) == QPoint(0, 0)
    assert win.top_toolbar.mapTo(win, QPoint(0, 0)) == QPoint(NAV_EXPANDED_WIDTH, 0)
    assert win.top_toolbar.width() == win.width() - NAV_EXPANDED_WIDTH
    assert win.sidebar_toggle_btn.size() == QSize(36, 36)
    assert win.cmd_palette_btn.size() == QSize(32, 32)
    assert win.view_toggle_btn.size() == QSize(32, 32)
    assert win.view_toggle_btn.isCheckable() is True
    assert win.brand_header_wrap.isVisible() is True
    assert win.brand_title_label.text() == "Music Toolbox"
    # Wide enough for full "Music Toolbox" (111px in Windows JhengHei UI 16px DemiBold) without clipping
    assert win.brand_title_label.width() >= 116
    assert not win.nav_logo_label.pixmap().isNull()
    toggle_pos_before = win.sidebar_toggle_btn.mapTo(win, QPoint(0, 0))
    brand_x_before = win.nav_logo_label.mapTo(win, QPoint(0, 0)).x()
    insp_w_before = win.inspector_pane.width()
    insp_left_before = win.inspector_pane.mapTo(win, QPoint(0, 0)).x()
    insp_right_before = win.inspector_pane.mapTo(win, QPoint(insp_w_before - 1, 0)).x()

    win.toggle_sidebar()
    app.processEvents()
    assert win.nav_sidebar.width() == NAV_COLLAPSED_WIDTH
    assert win.top_toolbar.mapTo(win, QPoint(0, 0)) == QPoint(NAV_COLLAPSED_WIDTH, 0)
    assert win.brand_header_wrap.isVisible() is True
    assert win.brand_title_label.text() == "Music Toolbox"
    assert win.brand_title_label.width() >= 116
    assert win.nav_logo_label.mapTo(win, QPoint(0, 0)).x() == brand_x_before
    assert win.sidebar_toggle_btn.mapTo(win, QPoint(0, 0)) == toggle_pos_before
    assert win.settings.sidebar_visible is False
    assert abs(win.inspector_pane.width() - insp_w_before) <= 1
    assert abs(win.inspector_pane.mapTo(win, QPoint(0, 0)).x() - insp_left_before) <= 1
    assert abs(win.inspector_pane.mapTo(win, QPoint(win.inspector_pane.width() - 1, 0)).x() - insp_right_before) <= 1

    win.toggle_sidebar()
    app.processEvents()
    assert win.nav_sidebar.width() == NAV_EXPANDED_WIDTH
    assert win.brand_header_wrap.isVisible() is True
    assert win.nav_logo_label.mapTo(win, QPoint(0, 0)).x() == brand_x_before
    assert win.sidebar_toggle_btn.mapTo(win, QPoint(0, 0)) == toggle_pos_before
    assert win.settings.sidebar_visible is True
    assert abs(win.inspector_pane.width() - insp_w_before) <= 1
    assert abs(win.inspector_pane.mapTo(win, QPoint(0, 0)).x() - insp_left_before) <= 1
    assert abs(win.inspector_pane.mapTo(win, QPoint(win.inspector_pane.width() - 1, 0)).x() - insp_right_before) <= 1

    # Preset popup menu uses fixed-width icon gutters (no text-padded "✓ " prefixes that misalign labels)
    preset_menu, _t_acts, _a_acts, _c_act, _m_act = win._build_preset_preview_menu()
    for act in preset_menu.actions():
        if act.isSeparator():
            continue
        assert "✓" not in act.text()
        assert not act.text().startswith(" ")
        assert not act.icon().isNull()
        if act.menu() is not None:
            for sub_act in act.menu().actions():
                if sub_act.isSeparator():
                    continue
                assert "✓" not in sub_act.text()
                assert not sub_act.text().startswith(" ")
                assert not sub_act.icon().isNull()
    preset_menu.deleteLater()

    # Persisted sidebar_visible across reloads
    assert load_settings(path=tmp_path / "settings.json").sidebar_visible is True

    # Theme & accent changes apply and persist immediately (no pending Apply/Revert bar)
    assert not hasattr(win, "apply_theme_btn")
    assert not hasattr(win, "revert_theme_btn")
    win._cycle_theme_mode()  # system -> light (persists immediately)
    app.processEvents()
    assert win.settings.theme_mode == "light"
    assert load_settings(path=tmp_path / "settings.json").theme_mode == "light"

    # Unrelated non-visual setting save preserves persisted appearance
    win.toggle_sidebar()
    app.processEvents()
    reloaded_mid = load_settings(path=tmp_path / "settings.json")
    assert reloaded_mid.sidebar_visible is False
    assert reloaded_mid.theme_mode == "light"
    win.toggle_sidebar()
    app.processEvents()

    # Applying OLED preset & accent color persists directly to settings.json
    win.apply_theme_settings(theme_mode="dark", theme_preset="oled", accent_color="#AF52DE", adaptive_accent=False)
    app.processEvents()
    assert win.settings.theme_preset == "oled"
    assert win.settings.accent_color == "#AF52DE"
    assert win._current_accent == "#AF52DE"
    assert win._palette.bg == "#000000"
    persisted_after_apply = load_settings(path=tmp_path / "settings.json")
    assert persisted_after_apply.theme_preset == "oled"
    assert persisted_after_apply.accent_color == "#AF52DE"

    # Categorized SettingsDialog navigation (5 English unified themes), AccentSwatchRow, immediate apply callback, and search filter
    applied_changes: list[tuple[str, str, bool]] = []
    dlg = SettingsDialog(
        win.settings,
        parent=win,
        on_preview_theme=lambda m, p, a: applied_changes.append((m, p, a)),
    )
    assert dlg.theme_combo.count() == 5
    dlg.search_settings_edit.setText("主題色")
    app.processEvents()
    assert dlg.page_stack.currentIndex() == 3
    dlg.search_settings_edit.clear()
    app.processEvents()
    dlg.theme_combo.setCurrentIndex(dlg.theme_combo.findData("nord"))
    app.processEvents()
    assert applied_changes and applied_changes[-1][:2] == ("dark", "nord")
    dlg.adaptive_accent_cb.setChecked(True)
    dlg.accent_swatch_row.set_color("#FF2D55", emit=True)
    app.processEvents()
    assert dlg.adaptive_accent_cb.isChecked() is False
    dlg.export_sidecar_lrc_cb.setChecked(True)
    dlg.auto_open_output_cb.setChecked(True)
    dlg.font_size_combo.setCurrentIndex(dlg.font_size_combo.findData(14))
    dlg.filename_template_combo.setEditText("{artist}/{album}/{title}")
    dlg.conflict_policy_combo.setCurrentIndex(dlg.conflict_policy_combo.findData(FileConflictPolicy.RENAME))
    assert dlg.close_behavior_combo.count() == 3
    dlg.close_behavior_combo.setCurrentIndex(dlg.close_behavior_combo.findData(CloseBehavior.MINIMIZE_TO_TRAY))
    dlg.notify_on_complete_cb.setChecked(False)
    res = dlg.result_settings()
    assert res.theme_mode == "dark" and res.theme_preset == "nord"
    assert res.accent_color == "#FF2D55"
    assert res.ui_font_size == 14
    assert res.export_sidecar_lrc is True
    assert res.auto_open_output_on_complete is True
    assert res.filename_template == "{artist}/{album}/{title}"
    assert res.file_conflict_policy == FileConflictPolicy.RENAME
    assert res.close_behavior == CloseBehavior.MINIMIZE_TO_TRAY
    assert res.minimize_to_tray is True
    assert res.notify_on_complete is False
    dlg.close_behavior_combo.setCurrentIndex(dlg.close_behavior_combo.findData(CloseBehavior.EXIT))
    res_exit = dlg.result_settings()
    assert res_exit.close_behavior == CloseBehavior.EXIT
    assert res_exit.minimize_to_tray is False

    # Uniform outer control heights across toolbars, inspector rows, footers, and SettingsDialog (Ok + Cancel only)
    dlg.show()
    app.processEvents()
    assert win.gd_search_box.height() == win.source_combo.height() == win.search_btn.height() == win.view_toggle_btn.height() == 32
    assert win.lyric_combo.height() == win.lyric_offset_spin.height() == 28
    assert win.lyric_style_combo.height() == win.refetch_lyrics_btn.height() == win.save_lyrics_btn.height() == 28
    assert win.queue_add_btn.height() == win.export_btn.height() == 32
    assert dlg.save_btn.height() == dlg.cancel_btn.height() == 32
    assert dlg.cancel_btn.x() < dlg.save_btn.x()
    assert dlg.theme_combo.height() == dlg.font_size_combo.height() == dlg.interval_spin.height() == 32
    assert len(dlg._nav_icon_names) == len(set(dlg._nav_icon_names)) == 6
    dlg.close()

    # Iconless Cover & Lyrics download buttons (including CoverLightboxDialog)
    assert win.save_cover_btn.icon().isNull() is True
    assert win.save_lyrics_btn.icon().isNull() is True
    cov_bytes = make_solid_image_bytes(64, 64, (24, 100, 220), fmt="JPEG")
    lightbox = CoverLightboxDialog(
        CoverArt(data=cov_bytes, mime="image/jpeg", width=64, height=64),
        win._palette,
        parent=win,
    )
    assert lightbox.download_btn.icon().isNull() is True
    lightbox.close()

    # CloseConfirmDialog defaults, Remember choice, and active-task wording
    close_dlg = CloseConfirmDialog(win._palette, parent=win)
    assert close_dlg.prompt_label.text() == "關閉視窗時"
    assert close_dlg.selected_behavior == CloseBehavior.MINIMIZE_TO_TRAY
    assert close_dlg.remember_choice is False
    close_dlg.show()
    app.processEvents()
    close_dlg.exit_radio.setChecked(True)
    close_dlg.remember_cb.setChecked(True)
    assert close_dlg.selected_behavior == CloseBehavior.EXIT
    assert close_dlg.remember_choice is True
    close_dlg.accept()
    app.processEvents()
    assert close_dlg.remember_choice is True

    close_dlg_act = CloseConfirmDialog(win._palette, has_active_task=True, show_remember=False, parent=win)
    assert "任務進行中" in close_dlg_act.prompt_label.text()
    assert close_dlg_act.remember_cb.isHidden() is True
    assert close_dlg_act.remember_choice is False
    close_dlg_act.close()

    # Volume mute icon toggle, collapsible advanced tags, search history, and click-to-seek timestamp parser
    assert win.preview_volume_slider.value() == 80
    win.preview_mute_btn.click()
    assert win.preview_volume_slider.value() == 0
    win.preview_mute_btn.click()
    assert win.preview_volume_slider.value() == 80

    assert win.more_tags_widget.isVisible() is False
    win.more_tags_btn.click()
    assert win.more_tags_widget.isVisible() is True
    win.more_tags_btn.click()
    assert win.more_tags_widget.isVisible() is False

    assert parse_line_timestamp_sec("[01:23.450]<01:23.450>Test lyric") == pytest.approx(83.45)
    assert parse_line_timestamp_sec("[ti:Midnight Echoes]") is None

    win._record_search_history("YOASOBI")
    assert load_settings(path=tmp_path / "settings.json").search_history[0] == "YOASOBI"

    # Immediate theme update persists without manual Apply step
    win.apply_theme_settings(theme_mode="dark", theme_preset="oled", accent_color="#34C759")
    assert win.settings.theme_preset == "oled"
    assert win.settings.accent_color == "#34C759"
    assert load_settings(path=tmp_path / "settings.json").accent_color == "#34C759"

    # Exactly ONE visible FluxSearchBox per page
    for mode_name in ("gd", "local", "batch", "queue"):
        win.set_mode(mode_name)
        app.processEvents()
        visible_boxes = [b for b in win.top_toolbar.findChildren(FluxSearchBox) if b.isVisible()]
        assert len(visible_boxes) == 1, f"mode={mode_name} visible search boxes={len(visible_boxes)}"
    win.set_mode("gd")
    app.processEvents()

    # Slim progress bar stays hidden while idle
    assert win.progress_bar.isVisible() is False

    # Empty state switches cleanly to table + inline FilterPillBar
    assert win.cand_table_wrap.stack.currentIndex() == 0
    assert win.cand_filter_bar.isVisible() is False

    # Candidate filtering hides mismatched rows cleanly & zero-shift UI stability
    q16 = AudioQualityInfo(is_flac=True, bits_per_sample=16, sample_rate_hz=44100, total_bytes=20_000_000, duration_sec=200.0)
    t1 = GDTrack(id="1", name="Song A", artists=["Artist"], album="Alb", pic_id="", lyric_id="", source="joox", audio_url="https://example.invalid/1.flac", quality=q16, is_variant_penalized=False)
    t2 = GDTrack(id="2", name="Song A (Live)", artists=["Artist"], album="Alb", pic_id="", lyric_id="", source="netease", is_variant_penalized=True)
    win.populate_candidates([t1, t2])
    win.apply_bundle_to_ui(TrackBundle(selected_track=t1))
    app.processEvents()
    assert win.cand_table_wrap.stack.currentIndex() == 1
    assert win.cand_filter_bar.isVisible() is True

    # Zero-shift 1: Toggling 24-bit lock leaves all StatusBar pill geometries and quality_badge height unchanged
    sb_24_before = win.status_24bit_pill.geometry()
    sb_out_before = win.open_output_btn.geometry()
    sb_theme_before = win.status_preset_pill.geometry()
    q_h_before = win.quality_badge.height()
    win.status_24bit_pill.click()
    app.processEvents()
    assert win.status_24bit_pill.geometry() == sb_24_before
    assert win.open_output_btn.geometry() == sb_out_before
    assert win.status_preset_pill.geometry() == sb_theme_before
    assert win.quality_badge.height() == q_h_before
    win.status_24bit_pill.click()
    app.processEvents()
    assert win.status_24bit_pill.geometry() == sb_24_before
    assert win.open_output_btn.geometry() == sb_out_before

    # Zero-shift 2: Switching themes does not shift adjacent StatusBar pills
    for _tid, lbl, m_val, p_val in UNIFIED_THEME_OPTIONS:
        win.apply_theme_settings(theme_mode=m_val, theme_preset=p_val)
        app.processEvents()
        assert win.status_preset_pill.text() == lbl
        assert win.status_24bit_pill.x() == sb_24_before.x()
        assert win.open_output_btn.x() == sb_out_before.x()
    win.apply_theme_settings(theme_mode="dark", theme_preset="oled")
    app.processEvents()

    # Zero-shift 3: Filter pills & lyrics offset buttons stay fixed on click
    pill_geoms_before = [b.geometry() for b in win.cand_filter_bar._buttons.values()]
    win.cand_filter_bar._buttons["joox"].click()
    app.processEvents()
    assert [b.geometry() for b in win.cand_filter_bar._buttons.values()] == pill_geoms_before

    off_w_before = win.lyric_offset_spin.width()
    lyr_combo_w_before = win.lyric_combo.width()
    win.lyric_offset_spin.stepDown()
    app.processEvents()
    assert win.lyric_offset_spin.width() == off_w_before
    assert win.lyric_combo.width() == lyr_combo_w_before
    win.lyric_offset_spin.setValue(0.0)
    app.processEvents()

    # Concise FluxDown-style system tray context menu matching exact in-app sidebar order
    tray_menu = win._build_tray_menu()
    tray_labels = [act.text() for act in tray_menu.actions() if not act.isSeparator()]
    assert tray_labels == [
        "主視窗",
        "線上搜尋",
        "本地補全",
        "批次補全",
        "下載佇列",
        "開啟輸出資料夾",
        "設定",
        "檢查更新",
        "退出",
    ]
    tray_icon_names = [name for _act, name in win._tray_actions]
    assert len(tray_icon_names) == len(set(tray_icon_names)) == 9
    win.hide()
    app.processEvents()
    assert tray_menu.actions()[0].text() == "主視窗"
    queue_act = next(act for act in tray_menu.actions() if act.text() == "下載佇列")
    queue_act.trigger()
    app.processEvents()
    assert win.isVisible() is True
    assert win._mode == "queue"
    win.set_mode("gd")
    app.processEvents()

    # Distinct vector glyphs across core UI icons
    glyph_names = (
        "terminal",
        "file_audio",
        "folder_plus",
        "queue",
        "app_window",
        "log_out",
        "search",
        "music",
        "folder",
        "download",
        "settings",
        "disc",
        "sparkles",
        "folder_open",
        "arrow_up_circle",
    )
    rendered_bytes: list[bytes] = []
    for gname in glyph_names:
        img = make_pixmap(gname, "#FFFFFF", size=16).toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        raw = bytes(img.bits()[: img.sizeInBytes()])
        assert any(raw), f"empty glyph: {gname}"
        rendered_bytes.append(raw)
    assert len(rendered_bytes) == len(set(rendered_bytes))

    # Smooth collapse/expand transition animations (sidebar, inspector drawer with true clipping below 440px, more_tags accordion)
    def _wait_anim_done(attr_name: str, *, sample_widget=None, check_brand: bool = False, timeout_ms: int = 1200) -> list[int]:
        widths: list[int] = []
        elapsed = 0
        while getattr(win, attr_name) is not None and elapsed < timeout_ms:
            if sample_widget is not None:
                widths.append(sample_widget.width())
            if check_brand:
                assert win.brand_header_wrap.isVisible() is True
                assert win.nav_logo_label.mapTo(win, QPoint(0, 0)).x() == brand_x_before
            QTest.qWait(20)
            elapsed += 20
        assert getattr(win, attr_name) is None, f"{attr_name} did not finish within {timeout_ms}ms"
        return widths

    insp_w_anim = win.inspector_pane.width()
    win.toggle_sidebar(animate=True)
    assert win._sidebar_anim is not None
    nav_mid = _wait_anim_done("_sidebar_anim", sample_widget=win.nav_sidebar, check_brand=True)
    assert any(NAV_COLLAPSED_WIDTH < w < NAV_EXPANDED_WIDTH for w in nav_mid), nav_mid
    assert win.nav_sidebar.width() == NAV_COLLAPSED_WIDTH
    assert abs(win.inspector_pane.width() - insp_w_anim) <= 1

    win.toggle_sidebar(animate=True)
    assert win._sidebar_anim is not None
    nav_exp_mid = _wait_anim_done("_sidebar_anim", sample_widget=win.nav_sidebar, check_brand=True)
    assert any(NAV_COLLAPSED_WIDTH < w < NAV_EXPANDED_WIDTH for w in nav_exp_mid), nav_exp_mid
    assert win.nav_sidebar.width() == NAV_EXPANDED_WIDTH
    assert abs(win.inspector_pane.width() - insp_w_anim) <= 1

    win._on_view_button_clicked(animate=True)
    assert win._inspector_anim is not None
    insp_close_mid = _wait_anim_done("_inspector_anim", sample_widget=win.inspector_pane)
    assert any(0 < w < 300 for w in insp_close_mid), insp_close_mid
    assert win.inspector_pane.isVisible() is False

    win._on_view_button_clicked(animate=True)
    assert win._inspector_anim is not None
    insp_open_mid = _wait_anim_done("_inspector_anim", sample_widget=win.inspector_pane)
    assert any(0 < w < 300 for w in insp_open_mid), insp_open_mid
    assert win.inspector_pane.isVisible() is True
    assert win.inspector_pane.width() >= 440

    win._toggle_more_tags(animate=True)
    assert win._more_tags_anim is not None
    _wait_anim_done("_more_tags_anim")
    assert win.more_tags_widget.isVisible() is True

    win._toggle_more_tags(animate=True)
    assert win._more_tags_anim is not None
    _wait_anim_done("_more_tags_anim")
    assert win.more_tags_widget.isVisible() is False

    win.apply_sidebar_filter("joox")
    assert win.candidate_table.isRowHidden(0) is False
    assert win.candidate_table.isRowHidden(1) is True
    win.apply_sidebar_filter("all")
    assert win.candidate_table.isRowHidden(1) is False

    # Toast clears both StatusBar and InspectorFooter without overlapping primary CTA, and invokes on_click once
    assert AppSettings().check_update_on_startup is True
    clicked_toast: list[bool] = []
    win.toast.show_toast("發現新版本 v9.9.9，點擊立即更新", on_click=lambda: clicked_toast.append(True))
    app.processEvents()
    assert win.toast._banner.isVisible() is True
    footer_top_y = win.inspector_footer.mapTo(win, QPoint(0, 0)).y()
    assert win.toast._banner.geometry().bottom() < footer_top_y
    QTest.mouseClick(win.toast._banner, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert clicked_toast == [True]
    assert win.toast._banner.isVisible() is False

    # View toggle hides/restores right inspector drawer in gd/local/batch
    assert win.view_toggle_btn.isVisible() is True
    assert win.inspector_pane.isVisible() is True
    win.view_toggle_btn.click()
    assert win.inspector_pane.isVisible() is False
    win.view_toggle_btn.click()
    assert win.inspector_pane.isVisible() is True

    # Duplicate queue add does not create duplicates
    win._add_selected_to_gd_queue([0, 1])
    assert len(win._gd_queue) == 2
    win._add_selected_to_gd_queue([0, 1])
    assert len(win._gd_queue) == 2

    # Queue view + live filtering + persistence + empty state transition
    win.set_mode("queue")
    app.processEvents()
    assert win.mode_stack.currentIndex() == 3
    assert win.left_table_stack.currentIndex() == 2
    assert win.view_toggle_btn.isVisible() is False
    assert win.inspector_pane.isVisible() is False
    assert win.queue_table_wrap.stack.currentIndex() == 1
    assert win.queue_table.rowCount() == 2
    win.queue_filter_input.setText("Live")
    app.processEvents()
    assert win.queue_table.isRowHidden(0) is True
    assert win.queue_table.isRowHidden(1) is False
    win.queue_filter_input.clear()
    app.processEvents()
    assert (tmp_path / "tasks.json").is_file()
    win._clear_gd_queue()
    assert win.queue_table_wrap.stack.currentIndex() == 0

    # Command palette filtering and keyboard execution
    triggered: list[str] = []
    pal = CommandPaletteDialog(
        [
            PaletteCommand("Alpha Action", "Desc A", "Ctrl+1", lambda: triggered.append("alpha")),
            PaletteCommand("Beta Switch", "Desc B", "Ctrl+2", lambda: triggered.append("beta")),
        ],
        parent=win,
    )
    pal.filter_edit.setText("beta")
    app.processEvents()
    assert pal.cmd_list.count() == 1
    QTest.keyClick(pal.filter_edit, Qt.Key.Key_Return)
    assert triggered == ["beta"]

    # CloseBehavior state machine: ASK -> cancel / MINIMIZE_TO_TRAY + Don't ask again / EXIT active-task guard / _quit_completely
    class _DummyTray:
        def __init__(self) -> None:
            self.messages: list[tuple[str, str]] = []
            self.hidden = False

        def isVisible(self) -> bool:
            return not self.hidden

        def showMessage(self, title: str, msg: str, *_args) -> None:
            self.messages.append((title, msg))

        def hide(self) -> None:
            self.hidden = True

    class _DummyWorker:
        def __init__(self, running: bool) -> None:
            self._running = running

        def isRunning(self) -> bool:
            return self._running

        def cancel(self) -> None:
            self._running = False

        def wait(self, _ms: int = 0) -> bool:
            return True

    tray_stub = _DummyTray()
    win._tray_icon = tray_stub
    prompt_responses: list[tuple[CloseBehavior | None, bool]] = [
        (None, False),  # 1: ASK -> cancel
        (CloseBehavior.MINIMIZE_TO_TRAY, True),  # 2: ASK -> minimize + remember
        (None, False),  # 3: EXIT with active worker -> cancel
    ]
    prompt_calls: list[tuple[bool, bool]] = []

    def _fake_prompt(*, has_active_task: bool, show_remember: bool = True):
        prompt_calls.append((has_active_task, show_remember))
        return prompt_responses.pop(0)

    monkeypatch.setattr(win, "_prompt_close_behavior", _fake_prompt)
    win._save_persisted_settings(close_behavior=CloseBehavior.ASK, minimize_to_tray=False)

    # 1: ASK + cancel leaves window open
    win.close()
    assert win.isVisible() is True
    assert len(prompt_calls) == 1
    assert win.settings.close_behavior == CloseBehavior.ASK

    # 2: ASK + MINIMIZE_TO_TRAY + Don't ask again persists preference and hides to tray
    win.close()
    assert win.isVisible() is False
    assert len(prompt_calls) == 2
    assert prompt_calls[-1] == (False, True)
    assert len(tray_stub.messages) == 1
    assert load_settings(path=tmp_path / "settings.json").close_behavior == CloseBehavior.MINIMIZE_TO_TRAY

    # 3: Subsequent closes hide directly without re-prompting
    win.show()
    app.processEvents()
    win.close()
    assert win.isVisible() is False
    assert len(prompt_calls) == 2

    # 4: Saved EXIT still prompts without Remember checkbox when a background worker is running
    win._save_persisted_settings(close_behavior=CloseBehavior.EXIT, minimize_to_tray=False)
    win._active_worker = _DummyWorker(True)
    win.show()
    app.processEvents()
    win.close()
    assert win.isVisible() is True
    assert len(prompt_calls) == 3
    assert prompt_calls[-1] == (True, False)

    # 5: Saved EXIT when idle exits without prompting
    win._active_worker = None
    win.close()
    assert win.isVisible() is False
    assert len(prompt_calls) == 3

    # 6: Explicit _quit_completely bypasses MINIMIZE_TO_TRAY without prompting
    win2 = MainWindow(
        settings=AppSettings(output_dir=str(tmp_path / "out"), close_behavior=CloseBehavior.MINIMIZE_TO_TRAY),
        settings_path=tmp_path / "settings2.json",
        tasks_path=tmp_path / "tasks2.json",
    )
    tray2 = _DummyTray()
    win2._tray_icon = tray2
    win2_prompts: list[bool] = []
    monkeypatch.setattr(win2, "_prompt_close_behavior", lambda **_kw: (win2_prompts.append(True) or (None, False)))
    win2.show()
    app.processEvents()
    win2._quit_completely()
    assert win2.isVisible() is False
    assert win2_prompts == []
    assert tray2.messages == []
    assert tray2.hidden is True


def test_source_modules_have_no_undefined_globals_or_excluded_qt() -> None:
    """Catch missing imports or excluded PySide6-Essentials modules at CI time."""
    src_root = Path(__file__).resolve().parents[1] / "src" / "music_toolbox"
    excluded = {
        "QtSvg",
        "QtNetwork",
        "QtOpenGL",
        "QtQml",
        "QtQuick",
        "QtSql",
        "QtXml",
        "PIL",
        "ImageDraw",
        "ImageFont",
        "ImageCms",
        "ImageTk",
        "ImageMorph",
        "ImageMath",
    }
    known_builtins = set(dir(builtins)) | {"__file__", "__name__", "__annotations__", "__doc__", "__package__"}

    def _collect_undef(tbl: symtable.SymbolTable, globals_defined: set[str], rel_path: Path) -> list[str]:
        errs: list[str] = []
        for sym in tbl.get_symbols():
            if sym.is_global() and sym.is_referenced() and not sym.is_assigned() and not sym.is_imported():
                name = sym.get_name()
                if name not in globals_defined and name not in known_builtins:
                    errs.append(f"{rel_path}: undefined global '{name}' in {tbl.get_name()}")
        for child in tbl.get_children():
            errs.extend(_collect_undef(child, globals_defined, rel_path))
        return errs

    problems: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        rel = py_file.relative_to(src_root)
        tree = ast.parse(source, filename=str(rel))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for ex in excluded:
                        if ex in alias.name:
                            problems.append(f"{rel}:{node.lineno} excluded Qt import '{alias.name}'")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for ex in excluded:
                    if ex in mod or any(ex in alias.name for alias in node.names):
                        problems.append(f"{rel}:{node.lineno} excluded Qt import from '{mod}'")

        st = symtable.symtable(source, str(rel), "exec")
        defined = {s.get_name() for s in st.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
        problems.extend(_collect_undef(st, defined, rel))

    assert problems == []

