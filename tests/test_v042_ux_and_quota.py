"""Tests for v0.4.2 quota auto-decay, 4-char queue toolbar, in-place cancel, and exact +/-10s seek."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QHelpEvent, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication

from music_toolbox.gd_client import GDClient, RateLimiter
from music_toolbox.models import AppSettings, CloseBehavior, GDQueueItem, GDTrack
from music_toolbox.pipeline import MusicPipeline
from music_toolbox.ui.icons import make_icon
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.quota_widgets import ApiQuotaCapsule


def _app() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def test_rate_limiter_next_release_sec_floor_and_idle_decay() -> None:
    rl = RateLimiter(max_per_window=5, window_sec=1.0, min_interval_sec=0.0)
    assert rl.next_release_sec() == 0.0

    # Sub-5ms remaining must never round down to 0.0 while slot is still in-window
    now = time.time()
    rl._buckets["gd"] = rl._buckets.setdefault("gd", rl._timestamps.__class__())
    rl._buckets["gd"].clear()
    rl._buckets["gd"].append(now - 0.998)
    rem_tiny = rl.next_release_sec(bucket="gd")
    assert rem_tiny >= 0.01

    rl._buckets["gd"].clear()
    rl.acquire(bucket="gd")
    used, lim, cd = rl.get_status(bucket="gd")
    assert (used, lim, cd) == (1, 5, 0.0)
    rem = rl.next_release_sec(bucket="gd")
    assert 0.0 < rem <= 1.05

    time.sleep(1.08)
    used2, lim2, cd2 = rl.get_status(bucket="gd")
    assert (used2, lim2, cd2) == (0, 5, 0.0)
    assert rl.next_release_sec(bucket="gd") == 0.0


def test_gd_client_quota_next_release_sec_delegates() -> None:
    client = GDClient(min_interval_sec=0.0)
    try:
        assert client.get_quota_next_release_sec() == 0.0
        client.rate_limiter.acquire(bucket=client.API_BUCKET)
        assert client.get_quota_next_release_sec() > 0.0
    finally:
        client.close()


def test_quota_capsule_live_tooltip_and_icons() -> None:
    _app()
    cap = ApiQuotaCapsule()
    try:
        cap.update_quota(3, 45, 0.0, next_release_sec=125.0)
        assert cap.label.text() == "API 3/45"
        assert "2m05s" in cap.toolTip()

        # Simulate 60s elapsed without polling; hovering recomputes live countdown
        cap._next_release_deadline -= 60.0
        cap.event(QHelpEvent(QEvent.Type.ToolTip, QPoint(4, 4), QPoint(4, 4)))
        assert "1m05s" in cap.toolTip()

        cap.update_quota(0, 45, 0.0, next_release_sec=0.0)
        assert cap.label.text() == "API 0/45"
        assert cap.toolTip() == "1 分鐘滑動額度"

        assert not make_icon("broom", "#94A3B8", size=16).isNull()
        assert not make_icon("forward_10", "#94A3B8", size=16).isNull()
        assert not make_icon("rewind_10", "#94A3B8", size=16).isNull()
    finally:
        cap.close()


def test_v042_queue_four_char_buttons_inplace_cancel_no_esc_and_lifecycle(tmp_path: Path) -> None:
    app = _app()
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    pipe = MusicPipeline(
        settings=settings,
        gd_client=GDClient(min_interval_sec=0.0, rate_limit_state_path=tmp_path / "rl.json"),
    )
    win = MainWindow(
        settings=settings,
        pipeline=pipe,
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    try:
        # 1. Queue toolbar & footer queue buttons unified to 4 characters
        for btn, expected in (
            (win.queue_new_btn, "新增下載"),
            (win.queue_view_start_btn, "開始下載"),
            (win.queue_retry_failed_btn, "重試失敗"),
            (win.queue_clear_done_btn, "清除完成"),
            (win.queue_clear_all_btn, "清空佇列"),
            (win.queue_add_btn, "加入佇列"),
            (win.queue_start_btn, "開始佇列"),
            (win.queue_clear_btn, "清空佇列"),
        ):
            assert btn.text() == expected
            assert len(btn.text()) == 4

        # 2. Compact 26x26 square footer cancel button (24px QSS content + 2px border) with no Esc shortcut
        assert win.footer_cancel_btn.property("compact") == "true"
        assert win.footer_cancel_btn.width() == 26
        assert win.footer_cancel_btn.height() == 26
        assert "Esc" not in win.footer_cancel_btn.toolTip()
        assert "Esc" not in win.cancel_btn.toolTip()
        esc_shortcuts = [
            sc for sc in win.findChildren(QShortcut) if sc.key() == QKeySequence("Escape")
        ]
        assert esc_shortcuts == []

        # 3. In-place footer cancel visible when busy with inspector open; status bar cancel hidden
        win.set_mode("gd")
        win._set_busy(True, "測試中")
        assert win.footer_cancel_btn.isVisibleTo(win)
        assert win.footer_cancel_btn.isEnabled()
        assert not win.cancel_btn.isVisibleTo(win)

        # 4. Fallback status cancel shown when inspector is hidden outside queue download
        win._inspector_hidden_by_user = True
        win._sync_progress_visibility(True)
        assert not win.footer_cancel_btn.isVisibleTo(win)
        assert win.cancel_btn.isVisibleTo(win)
        win._inspector_hidden_by_user = False
        win._set_busy(False, "已就緒")

        # 5. Real WorkerManager queue download start -> immediate 停止下載 -> cancel -> immediate 開始下載
        win._gd_queue.append(
            GDQueueItem(track=GDTrack(id="1", name="Song", artists=["A"], album="", pic_id="", lyric_id="", source="netease"))
        )
        win._refresh_queue_table()
        win.set_mode("queue")
        started = threading.Event()
        release_worker = threading.Event()

        def _slow_queue_job(cancel_event: threading.Event | None = None) -> tuple[int, int]:
            started.set()
            # Keep thread alive briefly even after cancel_event to simulate real HTTP/COM teardown
            release_worker.wait(timeout=2.0)
            return (0, 0)

        win._launch_worker(
            _slow_queue_job,
            on_success=lambda _res: None,
            status_text="佇列下載中 (1 首)...",
            use_cancel_callback=True,
            is_queue_job=True,
            job_kind="queue",
        )
        # Immediately on launch (before any item callback), toolbar shows 停止下載 and status cancel stays hidden
        assert win.queue_view_start_btn.text() == "停止下載"
        assert "Esc" not in win.queue_view_start_btn.toolTip()
        assert win.queue_view_start_btn.isEnabled()
        assert not win.cancel_btn.isVisibleTo(win)

        assert started.wait(timeout=2.0)
        # Click in-place 停止下載 while worker thread is still winding down -> must NOT stay stuck on 停止下載!
        win._on_queue_start_or_stop_clicked()
        app.processEvents()
        assert win.queue_view_start_btn.text() == "開始下載"
        assert not win.cancel_btn.isVisibleTo(win)

        release_worker.set()
        deadline = time.monotonic() + 2.0
        while win._workers.is_queue_busy and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)

        # 6. Normal queue completion cleanly resets start button back to 開始下載 even inside on_success
        done_seen: list[str] = []

        def _fast_queue_job() -> tuple[int, int]:
            return (1, 0)

        def _on_fast_done(_res: object) -> None:
            win._refresh_queue_table()
            done_seen.append(win.queue_view_start_btn.text())

        win._launch_worker(
            _fast_queue_job,
            on_success=_on_fast_done,
            status_text="佇列下載中 (1 首)...",
            is_queue_job=True,
            job_kind="queue",
        )
        deadline = time.monotonic() + 2.0
        while not done_seen and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert done_seen == ["開始下載"]
        assert win.queue_view_start_btn.text() == "開始下載"

        # 7. Quota auto-decay timer schedules on usage, pauses in tray deep sleep, and resumes on restore
        win.pipeline.gd_client.rate_limiter.acquire(bucket=win.pipeline.gd_client.API_BUCKET)
        win._refresh_api_quota_from_limiter()
        assert win._quota_decay_timer.isActive()
        assert win.api_quota_capsule.label.text().startswith("API 1/")

        win.hide()
        win._enter_tray_deep_sleep()
        assert not win._quota_decay_timer.isActive()

        win._restore_from_tray()
        assert win._quota_decay_timer.isActive()
    finally:
        win._quit_completely()


def test_v042_preview_seek_10s_symmetry_and_zero_decimal_drift(tmp_path: Path, monkeypatch) -> None:
    _app()
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    pipe = MusicPipeline(
        settings=settings,
        gd_client=GDClient(min_interval_sec=0.0, rate_limit_state_path=tmp_path / "rl.json"),
    )
    win = MainWindow(
        settings=settings,
        pipeline=pipe,
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    try:
        assert win.preview_back10_btn.toolTip() == "倒轉 10 秒"
        assert win.preview_fwd10_btn.toolTip() == "快轉 10 秒"

        sought: list[float] = []
        monkeypatch.setattr(win.audio_player, "seek", lambda sec: sought.append(sec))
        win._update_preview_source("https://example.com/song.flac", 240.0)
        win.audio_player._state = "playing"
        win._refresh_preview_transport_state()

        # Exact fractional timestamp on a 240s track (1 slider tick = 0.24s) must NOT drift!
        win._on_preview_position_changed(12.34, 240.0)
        assert win.preview_elapsed_label.text() == "00:12.34"

        win.preview_fwd10_btn.click()
        assert sought[-1] == 22.34
        assert win.preview_elapsed_label.text() == "00:22.34"

        # Rapid second +10s stacks cleanly onto pending seek target without drift
        win.preview_fwd10_btn.click()
        assert sought[-1] == 32.34
        assert win.preview_elapsed_label.text() == "00:32.34"

        # Rewind -10s twice returns to exact 12.34
        win.preview_back10_btn.click()
        assert sought[-1] == 22.34
        assert win.preview_elapsed_label.text() == "00:22.34"

        win.preview_back10_btn.click()
        assert sought[-1] == 12.34
        assert win.preview_elapsed_label.text() == "00:12.34"

        # Keyboard Left/Right arrows also step by exact +/-10.0s
        win._on_preview_position_changed(12.34, 240.0)
        ev_right = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.NoModifier)
        assert win.eventFilter(win, ev_right) is True
        assert sought[-1] == 22.34

        ev_left = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left, Qt.KeyboardModifier.NoModifier)
        assert win.eventFilter(win, ev_left) is True
        assert sought[-1] == 12.34

        # Short edge seek (0.50s -> -10s -> 0.00s) is not pulled back by stale 0.50s poll
        win._pending_seek_target = None
        win._on_preview_position_changed(0.50, 240.0)
        win.preview_back10_btn.click()
        assert sought[-1] == 0.0
        assert win.preview_elapsed_label.text() == "00:00.00"
        win._on_preview_position_changed(0.50, 240.0)
        assert win.preview_elapsed_label.text() == "00:00.00"
        win._on_preview_position_changed(0.05, 240.0)
        assert win.preview_elapsed_label.text() == "00:00.05"
    finally:
        win._quit_completely()
