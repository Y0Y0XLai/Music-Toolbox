"""Offscreen PySide6 tests for UI widgets, taskbar progress, QSS accent overlay, lyrics view, and HiDPI covers."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.models import AppSettings, CloseBehavior, GDQueueItem, GDTrack
from music_toolbox.ui.dpi_utils import effective_dpr, render_hidpi_cover_pixmap
from music_toolbox.ui.lyrics_preview import DualModeLyricsView, parse_clean_lyric_lines
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.queue_controller import _queue_item_state
from music_toolbox.ui.quota_widgets import (
    ApiQuotaCapsule,
    MultiStageProgressBar,
    SearchModeCapsuleBar,
    format_eta,
)
from music_toolbox.ui.taskbar_progress import WindowsTaskbarProgress
from music_toolbox.ui.theme_accent import (
    build_accent_overlay_qss,
    compose_fast_theme_qss,
    get_static_base_qss,
)


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_api_quota_capsule_states_and_cooldown() -> None:
    _get_app()
    cap = ApiQuotaCapsule()
    cap.update_quota(10, 45, 0.0)
    assert cap.visual_state == "normal"
    assert cap.label.text() == "API 10/45"

    cap.update_quota(38, 45, 0.0)
    assert cap.visual_state == "warning"
    assert cap.label.text() == "API 38/45"

    cap.update_quota(45, 45, 18.0)
    assert cap.visual_state == "cooldown"
    assert "冷卻 18 秒" in cap.label.text()

    cap.update_quota(12, 45, 0.0)
    assert cap.visual_state == "normal"
    cap.close()


def test_multi_stage_progress_bar_and_eta() -> None:
    _get_app()
    assert format_eta(0, 1000.0) == ""
    assert format_eta(5000, 0.0) == ""
    assert format_eta(10_000, 1_000.0) == "約 10 秒"
    assert format_eta(125_000, 1_000.0) == "約 2 分 05 秒"
    assert format_eta(3_900_000, 1_000.0) == "約 1 小時 05 分"

    bar = MultiStageProgressBar()
    bar.set_stage("probing")
    assert bar.current_stage == "probing"
    assert bar.stage_label.text() == "探測音質"

    bar.set_stage("downloading", progress=45, speed_bps=2_000_000.0, downloaded_bytes=10_000_000, total_bytes=20_000_000)
    assert bar.stage_label.text() == "下載中"
    assert "約 5 秒" in bar.detail_label.text()

    bar.set_stage("packaging", progress=95)
    assert bar.stage_label.text() == "封面／歌詞封裝"

    bar.reset()
    assert bar.current_stage == "idle"
    bar.close()


def test_search_mode_capsule_bar_signals() -> None:
    _get_app()
    bar = SearchModeCapsuleBar()
    modes: list[str] = []
    bar.mode_changed.connect(modes.append)

    assert bar.current_mode == "track"
    assert not hasattr(bar, "import_json_btn")
    bar.set_mode("album")
    bar.set_mode("album")
    bar.set_mode("track")
    assert modes == ["album", "track"]
    bar.close()


def test_windows_taskbar_progress_safe_noop_in_offscreen() -> None:
    _get_app()
    tb = WindowsTaskbarProgress()
    assert tb.is_supported_environment() is False
    tb.set_state(None, "normal")
    tb.set_progress(None, 5, 10)
    tb.clear(None)
    tb.release()


def test_queue_item_state_recognizes_active_vs_pending() -> None:
    tr = GDTrack(id="1", name="Song", artists=["A"], album="Alb", pic_id="p", lyric_id="1", source="netease")
    assert _queue_item_state(GDQueueItem(track=tr, candidates=[tr], status="待下載")) == "pending"
    assert _queue_item_state(GDQueueItem(track=tr, candidates=[tr], status="下載中...")) == "active"
    assert _queue_item_state(GDQueueItem(track=tr, candidates=[tr], status="處理中...")) == "active"
    assert _queue_item_state(GDQueueItem(track=tr, candidates=[tr], status="已完成")) == "done"


def test_main_window_search_mode_bar_not_clipped_at_min_width() -> None:
    app = _get_app()
    win = MainWindow(AppSettings(close_behavior=CloseBehavior.EXIT, check_update_on_startup=False))
    try:
        win.resize(1080, 720)
        win.show()
        app.processEvents()
        assert win.search_mode_bar.isVisible()
        assert list(win.search_mode_bar._buttons.keys()) == ["track", "album"]
        win.set_mode("local")
        app.processEvents()
        assert not win.search_mode_bar.isVisible()
    finally:
        win._quit_completely()


def test_qss_static_base_cached_and_dynamic_accent_overlay() -> None:
    _get_app()
    get_static_base_qss.cache_clear()
    base = get_static_base_qss(is_dark=True, preset="default", base_font_px=14)
    q1 = compose_fast_theme_qss(is_dark=True, accent_hex="#8B5CF6", preset="default", base_font_px=14)
    q2 = compose_fast_theme_qss(is_dark=True, accent_hex="#EF4444", preset="default", base_font_px=14)
    assert get_static_base_qss.cache_info().hits >= 2
    assert "#8B5CF6" in q1 and "#EF4444" in q2
    assert "#8B5CF6" not in q2
    assert "#0A84FF" not in q2
    overlay = build_accent_overlay_qss(accent_hex="#10B981", is_dark=False)
    assert len(overlay) < len(base) // 3
    assert "#10B981" in overlay
    for selector in (
        'QLabel#NavTitle[active="true"]',
        "QPushButton#PrimaryButton:disabled",
        "QCheckBox::indicator:checked",
        "QTableWidget::item:selected",
        "QPushButton#ModePillBtn:checked",
    ):
        assert selector in overlay


def test_dual_mode_lyrics_preview_sync_and_lossless_toggle() -> None:
    _get_app()
    sample_lrc = (
        "[ti:群青]\n"
        "[00:01.000]<00:01.000>嗚呼<00:01.800>いつもの\n"
        "[00:04.500]<00:04.500>朝が<00:05.200>来る\n"
    )
    parsed = parse_clean_lyric_lines(sample_lrc)
    assert len(parsed) == 2
    assert parsed[0][1] == "嗚呼いつもの"
    assert parsed[1][1] == "朝が来る"

    view = DualModeLyricsView()
    assert view.preview_btn.text() == "預覽"
    assert view.edit_btn.text() == "編輯"
    view.set_lyrics(sample_lrc)
    assert view.view_mode == "preview"
    assert view.preview_list.count() == 2
    assert view.preview_list.item(0).text() == "嗚呼いつもの"

    assert view.set_playback_position(1.5) == 0
    assert view.set_playback_position(5.0) == 1

    view.set_view_mode("edit")
    assert view.view_mode == "edit"
    # Typing in edit mode defers preview_list rebuild until switching back to preview
    view.raw_editor.setPlainText(sample_lrc + "[00:08.000]新しい行\n")
    assert view.preview_list.count() == 2
    view.set_view_mode("preview")
    assert view.preview_list.count() == 3
    view.close()


def test_hidpi_cover_pixmap_scales_to_125_and_150_dpr() -> None:
    _get_app()
    assert 1.0 <= effective_dpr() <= 4.0
    raw_jpg = make_solid_image_bytes(300, 300, (50, 120, 210), fmt="JPEG")

    pm_125 = render_hidpi_cover_pixmap(raw_jpg, logical_size=120, dpr=1.25)
    assert not pm_125.isNull()
    assert pm_125.width() == 150
    assert pm_125.devicePixelRatio() == 1.25

    pm_150 = render_hidpi_cover_pixmap(raw_jpg, logical_size=120, dpr=1.5)
    assert not pm_150.isNull()
    assert pm_150.width() == 180
    assert pm_150.devicePixelRatio() == 1.5
