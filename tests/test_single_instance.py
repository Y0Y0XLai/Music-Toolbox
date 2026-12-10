"""Tests for Windows single-instance guard and non-sticky bring-to-front window raising."""

from __future__ import annotations

import os
import sys
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMainWindow

import music_toolbox.app as app_mod
from music_toolbox.single_instance import SingleInstanceGuard
from music_toolbox.ui.win_chrome import bring_window_to_front, is_window_topmost


def _get_app() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def test_single_instance_mutex_exclusivity_and_release() -> None:
    if sys.platform != "win32":
        return

    key = f"MusicToolbox.UnitTest.{uuid.uuid4().hex}"
    g1 = SingleInstanceGuard(key)
    g2 = SingleInstanceGuard(key)
    g3 = SingleInstanceGuard(key)
    try:
        assert g1.acquire() is True
        assert g1.msg_id != 0
        assert g2.acquire() is False
        assert g2.msg_id == g1.msg_id

        g1.release()
        assert g3.acquire() is True
    finally:
        g3.release()
        g2.release()
        g1.release()


def test_app_main_exits_early_and_notifies_when_already_running(monkeypatch) -> None:
    events: list[str] = []

    class _FakeGuard:
        def acquire(self) -> bool:
            events.append("acquire")
            return False

        def notify_existing(self) -> bool:
            events.append("notify")
            return True

        def release(self, _app=None) -> None:
            events.append("release")

    def _fail_ctor(*_args, **_kwargs):
        raise AssertionError("MainWindow must not be constructed on duplicate launch")

    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setattr(app_mod, "SingleInstanceGuard", lambda: _FakeGuard())
    monkeypatch.setattr(app_mod, "MainWindow", _fail_ctor)

    rc = app_mod.main([])
    assert rc == 0
    assert events == ["acquire", "notify"]


def test_bring_window_to_front_restores_hidden_and_minimized_without_topmost() -> None:
    app = _get_app()
    win = QMainWindow()
    try:
        # Hidden -> visible without Always-on-Top
        win.hide()
        bring_window_to_front(win)
        app.processEvents()
        assert win.isVisible() is True
        assert is_window_topmost(win) is False

        # Minimized -> restored normal
        win.showMinimized()
        app.processEvents()
        bring_window_to_front(win)
        app.processEvents()
        assert win.isMinimized() is False
        assert is_window_topmost(win) is False

        # Maximized -> minimized -> stays maximized on restore
        win.showMaximized()
        win.setWindowState(win.windowState() | Qt.WindowState.WindowMinimized)
        bring_window_to_front(win)
        app.processEvents()
        assert win.isMinimized() is False
        assert bool(win.windowState() & Qt.WindowState.WindowMaximized) is True
        assert is_window_topmost(win) is False
    finally:
        win.close()


def test_hidden_window_quit_exits_event_loop_and_cleans_tray_and_timers(tmp_path) -> None:
    """Regression test: quitting from system tray while MainWindow is hidden must exit app.exec() with zero zombie loop."""
    from PySide6.QtCore import QTimer

    from music_toolbox.models import AppSettings, CloseBehavior
    from music_toolbox.ui.main_window import MainWindow

    app = _get_app()
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        close_behavior=CloseBehavior.MINIMIZE_TO_TRAY,
        check_update_on_startup=False,
    )
    win = MainWindow(settings=settings, settings_path=tmp_path / "settings.json")
    win.show()
    app.processEvents()

    # Simulate user minimizing to tray (hiding window) while startup update timer is armed
    win._startup_update_timer.start(60_000)
    win.hide()
    app.processEvents()
    assert win.isVisible() is False

    exited_by_quit = [False]
    timed_out = [False]

    def _on_about_to_quit() -> None:
        exited_by_quit[0] = True

    def _on_timeout() -> None:
        timed_out[0] = True
        app.quit()

    app.aboutToQuit.connect(_on_about_to_quit)
    fallback_timer = QTimer()
    fallback_timer.setSingleShot(True)
    fallback_timer.timeout.connect(_on_timeout)

    try:
        QTimer.singleShot(30, win._quit_completely)
        fallback_timer.start(1500)
        app.exec()
    finally:
        fallback_timer.stop()
        try:
            app.aboutToQuit.disconnect(_on_about_to_quit)
        except Exception:
            pass

    assert timed_out[0] is False
    assert exited_by_quit[0] is True
    assert win._is_closing is True
    assert win._startup_update_timer.isActive() is False
    assert win._tray_icon is None
    assert win._tray_menu is None
    assert win._had_lingering_workers is False


def test_worker_manager_shutdown_cancels_queue_workers_and_detaches_stuck_threads() -> None:
    """WorkerManager.shutdown() must cancel all active/update/queue/retired workers and report lingering threads safely."""
    import threading
    import time

    from PySide6.QtCore import QObject

    from music_toolbox.ui.worker_manager import WorkerManager

    _get_app()
    host = QObject()
    mgr = WorkerManager(host)
    started = threading.Event()
    release = threading.Event()

    def _cancellable(*, cancel_event: threading.Event) -> str:
        started.set()
        while not cancel_event.is_set():
            time.sleep(0.01)
        return "done"

    mgr.launch(
        _cancellable,
        on_success=lambda _r: None,
        on_error=lambda _e: None,
        bind_cancel=True,
        is_queue_job=True,
    )
    assert started.wait(timeout=1.0) is True
    assert mgr.shutdown(active_timeout_ms=1000, retired_timeout_ms=500) is True

    # Simulate a stuck network socket that ignores cancel_event past timeout
    stuck_started = threading.Event()

    def _stuck(*, cancel_event: threading.Event) -> str:
        _ = cancel_event
        stuck_started.set()
        release.wait(timeout=3.0)
        return "late"

    _, stuck_worker = mgr.launch(
        _stuck,
        on_success=lambda _r: None,
        on_error=lambda _e: None,
        bind_cancel=True,
    )
    assert stuck_started.wait(timeout=1.0) is True
    try:
        assert mgr.shutdown(active_timeout_ms=50, retired_timeout_ms=50) is False
        assert stuck_worker.parent() is None
    finally:
        release.set()
        stuck_worker.wait(1000)


def test_startup_and_dialogs_emit_zero_stray_toplevel_shows(tmp_path) -> None:
    """Regression test: constructing MainWindow and all dialogs must never flash parentless top-level widgets."""
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtWidgets import QWidget

    from music_toolbox.models import AppSettings, CloseBehavior
    from music_toolbox.ui.dialogs import CloseConfirmDialog, GDCustomSourceDialog, UpdateDialog
    from music_toolbox.ui.main_window import MainWindow
    from music_toolbox.ui.settings_dialog import SettingsDialog
    from music_toolbox.updater import ReleaseInfo

    app = _get_app()
    stray_shows: list[tuple[str, str]] = []

    class _ShowWatcher(QObject):
        def eventFilter(self, obj: QObject, ev: QEvent) -> bool:
            if isinstance(obj, QWidget) and obj.isWindow() and ev.type() == QEvent.Type.Show:
                stray_shows.append((type(obj).__name__, obj.objectName()))
            return False

    watcher = _ShowWatcher()
    app.installEventFilter(watcher)
    win: MainWindow | None = None
    dialogs: list[QWidget] = []
    try:
        win = MainWindow(
            settings=AppSettings(
                output_dir=str(tmp_path / "out"),
                close_behavior=CloseBehavior.EXIT,
                check_update_on_startup=False,
            ),
            settings_path=tmp_path / "settings.json",
            tasks_path=tmp_path / "tasks.json",
        )
        dialogs = [
            SettingsDialog(win.settings, parent=win),
            CloseConfirmDialog(win._palette, show_remember=True, parent=win),
            UpdateDialog(
                ReleaseInfo(
                    version="9.9.9",
                    tag_name="v9.9.9",
                    title="Test",
                    body="Notes",
                    html_url="https://example.com/release",
                    asset_name="pkg.zip",
                    asset_url="https://example.com/pkg.zip",
                ),
                win._palette,
                parent=win,
            ),
            GDCustomSourceDialog(["joox", "netease"], 999, win._palette, parent=win),
        ]
        assert stray_shows == [], f"Unexpected top-level window flashes during __init__: {stray_shows}"
    finally:
        app.removeEventFilter(watcher)
        for dlg in dialogs:
            dlg.close()
        if win is not None:
            win._quit_completely()

