"""Offscreen PySide6 tests for PR 3 UI widgets, taskbar progress, and non-blocking queue mutations."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from music_toolbox.models import GDQueueItem, GDTrack
from music_toolbox.ui.queue_controller import _queue_item_state
from music_toolbox.ui.quota_widgets import (
    ApiQuotaCapsule,
    MultiStageProgressBar,
    SearchModeCapsuleBar,
    format_eta,
)
from music_toolbox.ui.taskbar_progress import WindowsTaskbarProgress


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
    assert "冷卻 18s" in cap.label.text()

    cap.update_quota(12, 45, 0.0)
    assert cap.visual_state == "normal"
    cap.close()


def test_multi_stage_progress_bar_and_eta() -> None:
    _get_app()
    assert format_eta(0, 1000.0) == ""
    assert format_eta(5000, 0.0) == ""
    assert format_eta(10_000, 1_000.0) == "約 10s"
    assert format_eta(125_000, 1_000.0) == "約 2m 05s"

    bar = MultiStageProgressBar()
    bar.set_stage("probing")
    assert bar.current_stage == "probing"
    assert bar.stage_label.text() == "探測音質"

    bar.set_stage("downloading", progress=45, speed_bps=2_000_000.0, downloaded_bytes=10_000_000, total_bytes=20_000_000)
    assert bar.stage_label.text() == "下載中"
    assert "約 5s" in bar.detail_label.text()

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
    bar.set_mode("album")
    bar.set_mode("playlist")
    bar.set_mode("playlist")
    assert modes == ["album", "playlist"]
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
    from music_toolbox.models import AppSettings, CloseBehavior
    from music_toolbox.ui.main_window import MainWindow

    app = _get_app()
    win = MainWindow(AppSettings(close_behavior=CloseBehavior.EXIT, check_update_on_startup=False))
    try:
        win.resize(1080, 720)
        win.show()
        app.processEvents()
        assert win.search_mode_bar.isVisible()
        assert win.search_mode_bar.import_json_btn.geometry().right() <= win.search_mode_bar.width()
        win.set_mode("local")
        app.processEvents()
        assert not win.search_mode_bar.isVisible()
    finally:
        win._quit_completely()
