"""Clean collapsible-nav desktop window coordinator for Music Toolbox."""

from __future__ import annotations

import gc
import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QTimer, QVariantAnimation, Qt, Signal
from PySide6.QtGui import QPixmapCache
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow, QMenu, QMessageBox, QSystemTrayIcon, QWidget

from .. import __version__ as APP_VERSION
from ..audio_player import AudioPreviewPlayer
from ..config import get_app_root
from ..duplicate_guard import OutputDirIndex
from ..formatting import SpeedTracker, format_eta, format_speed
from ..models import (
    AppSettings,
    AudioQualityInfo,
    BatchItem,
    CloseBehavior,
    CoverArt,
    DownloadCancelledError,
    GDQueueItem,
    GDTrack,
    LyricsStyle,
    TrackBundle,
)
from ..pipeline import MusicPipeline, OutputSkippedError
from ..preview_cache import PreviewAudioCache
from ..task_store import load_task_queue
from .batch_controller import _BatchMixin, _batch_item_state
from .chrome_controller import _ChromeMixin
from .icons import make_icon
from .inspector_controller import _InspectorMixin
from .main_window_builders import (
    NAV_COLLAPSED_WIDTH,
    NAV_EXPANDED_WIDTH,
    SUPPORTED_IMAGE_EXTS,
    _WindowBuilderMixin,
)
from .queue_controller import _QueueMixin, _queue_item_state
from .taskbar_progress import WindowsTaskbarProgress
from .theme import resolve_effective_accent, resolve_is_dark, resolve_theme_palette
from .widgets import DropOverlay, GlobalToolTipStyler, ToastManager
from .win_chrome import bring_window_to_front, trim_process_working_set
from .worker_manager import WorkerManager
from .workspace_controller import _ModeWorkspaceState, _WorkspaceMixin

__all__ = [
    "MainWindow",
    "NAV_COLLAPSED_WIDTH",
    "NAV_EXPANDED_WIDTH",
    "SUPPORTED_IMAGE_EXTS",
    "_batch_item_state",
    "_queue_item_state",
]


_LOGGER = logging.getLogger("music_toolbox")


class MainWindow(
    _WindowBuilderMixin,
    _ChromeMixin,
    _WorkspaceMixin,
    _BatchMixin,
    _QueueMixin,
    _InspectorMixin,
    QMainWindow,
):
    """Unified single-sidebar desktop GUI for GD search, local repair, batch completion, and download queue."""

    _api_quota_changed = Signal(int, int, float)
    _api_health_changed = Signal(str, str)
    _output_index_ready = Signal()

    def __init__(
        self,
        settings: AppSettings,
        pipeline: MusicPipeline | None = None,
        parent: QWidget | None = None,
        settings_path: Path | None = None,
        tasks_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self._settings_path = settings_path
        self._tasks_path = (
            tasks_path
            if tasks_path is not None
            else (
                settings_path.parent / "tasks.json"
                if settings_path is not None
                else get_app_root() / "tasks.json"
            )
        )
        self.pipeline = pipeline or MusicPipeline(settings=settings)

        self._mode = "gd"  # "gd" | "local" | "batch" | "queue"
        self._gd_searched = False
        self._searching_mode: str | None = None
        self._last_gd_search: tuple[str, str, str] | None = None
        self._gd_last_error = ""
        self._local_last_error = ""
        self._workspace_states: dict[str, _ModeWorkspaceState] = {
            "gd": _ModeWorkspaceState(),
            "local": _ModeWorkspaceState(),
        }
        self._candidates: list[GDTrack] = []
        self._current_bundle: TrackBundle | None = None
        self._current_cover: CoverArt | None = None
        self._cover_candidates: list[CoverArt] = []
        self._active_cover_idx: int = -1
        self._local_audio_path: Path | None = None

        self._batch_folder: Path | None = None
        self._batch_items: list[BatchItem] = []
        self._active_batch_idx: int | None = None
        self._gd_queue: list[GDQueueItem] = load_task_queue(path=self._tasks_path)
        self._original_meta: dict[str, str] = {}
        self._probed_qualities: dict[tuple[int, str, str], AudioQualityInfo | None] = {}
        self._probing_track_keys: set[tuple[int, str, str]] = set()
        self._user_locked_audio_source_bundle_id: int | None = None
        self._direct_export_queue_item: GDQueueItem | None = None

        self._source_filter = "all"
        self._batch_filter = "all"
        self._queue_filter = "all"
        self._inspector_owner_mode = "gd"
        self._sidebar_expanded = bool(settings.sidebar_visible)
        self._inspector_hidden_by_user = False
        self._saved_inspector_width = max(440, min(900, int(settings.inspector_width or 520)))

        self._workers = WorkerManager(self)
        self._active_job_kind: str | None = None
        self._queue_job_active: bool = False
        self._foreground_busy: bool = False
        self._latest_release: Any = None
        self._suppress_table_select = False
        self._suppress_batch_events = False
        self._suppress_editor_sync = False
        self._suppress_history_popup = False
        self._force_quit = False
        self._is_closing = False
        self._closing_preserve_parts = threading.Event()
        self._had_lingering_workers = False
        self._tray_notified_once = False
        self._tray_icon: QSystemTrayIcon | None = None
        self._tray_menu: QMenu | None = None
        self._tray_actions: list[tuple[Any, str]] = []
        self._sidebar_anim: QVariantAnimation | None = None
        self._inspector_anim: QVariantAnimation | None = None
        self._more_tags_anim: QVariantAnimation | None = None

        self._is_dark = resolve_is_dark(settings.theme_mode, preset=settings.theme_preset)
        self._current_accent = resolve_effective_accent(
            is_dark=self._is_dark,
            preset=settings.theme_preset,
            accent_color=settings.accent_color,
        )
        self._palette = resolve_theme_palette(
            is_dark=self._is_dark,
            preset=settings.theme_preset,
            accent_hex=self._current_accent,
        )
        self._last_theme_key: tuple[bool, str, str, int] | None = None
        self._last_static_theme_key: tuple[bool, str, int] | None = None
        self._last_accent_theme_key: tuple[bool, str, str] | None = None
        self._adaptive_theme_timer = QTimer(self)
        self._adaptive_theme_timer.setSingleShot(True)
        self._adaptive_theme_timer.timeout.connect(self._apply_theme)

        self._tray_sleep_timer = QTimer(self)
        self._tray_sleep_timer.setSingleShot(True)
        self._tray_sleep_timer.timeout.connect(self._enter_tray_deep_sleep)
        self._in_tray_sleep = False

        self._quota_decay_timer = QTimer(self)
        self._quota_decay_timer.setSingleShot(True)
        self._quota_decay_timer.timeout.connect(self._refresh_api_quota_from_limiter)
        self._output_dir_index = OutputDirIndex()
        self._last_speed_bps = 0.0
        self._lyrics_cleared = False

        self.preview_cache = PreviewAudioCache(max_entries=5)
        self._preview_source = ""
        self._preview_cache_key = ""
        self._preview_ext = ".flac"
        self._preview_duration = 0.0
        self._preview_position = 0.0
        self._playing_source = ""
        self._playing_cache_key = ""
        self._playing_ext = ".flac"
        self._playing_mode = ""
        self._playing_duration = 0.0
        self._playing_track: GDTrack | None = None
        self._playing_title = ""
        self._playing_artist = ""
        self._playing_batch_idx: int | None = None
        self._preview_stall_retries = 0
        self._preview_url_refresh_retries = 0
        self._preview_refreshing_url = False
        self._preview_last_start_pos = 0.0
        self._preview_url_fetched_at: dict[str, float] = {}
        self._last_nonzero_volume = 80
        self._slider_dragging = False
        self._preview_shuffle = False
        self._preview_repeat = "off"  # "off" | "all" | "one"
        self._autoplay_after_bundle_load = False
        self._pending_seek_origin = 0.0
        self._pending_seek_target: float | None = None
        self._pending_seek_until = 0.0
        self._last_highlighted_line: int | None = None
        self._lyric_ts_cache: list[tuple[float, int]] | None = None
        self._raw_lyric_offset_ms = 0
        self.audio_player = AudioPreviewPlayer(parent=self)
        self._taskbar_progress = WindowsTaskbarProgress()

        self.setWindowTitle("Music Toolbox")
        self.setMinimumSize(1080, 720)
        init_w = max(1080, int(settings.window_width or 1280))
        init_h = max(720, int(settings.window_height or 820))
        self.resize(init_w, init_h)
        if settings.window_maximized:
            self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)
        self.setAcceptDrops(True)

        self._build_ui()
        self._tooltip_styler = GlobalToolTipStyler(self)
        app_inst = QApplication.instance()
        if isinstance(app_inst, QApplication):
            app_inst.installEventFilter(self._tooltip_styler)
        self.toast = ToastManager(self)
        self.drop_overlay = DropOverlay(self)
        self._setup_search_history_popup()
        self._init_tray()
        self._setup_shortcuts()
        self.audio_player.state_changed.connect(self._on_preview_state_changed)
        self.audio_player.position_changed.connect(self._on_preview_position_changed)
        self.audio_player.playback_ended.connect(self._on_preview_playback_ended)
        self.audio_player.stream_stalled.connect(self._on_preview_stream_stalled)
        self.audio_player.error_occurred.connect(self._on_preview_error)
        self._update_output_label()
        self._refresh_queue_table()
        self._sync_mode_ui()
        self._apply_theme()
        self._api_quota_changed.connect(self._on_api_quota_updated)
        self._api_health_changed.connect(self._on_api_health_updated)
        self._output_index_ready.connect(self._on_output_dir_index_ready)
        self.api_quota_capsule.retry_requested.connect(self._recheck_gd_connection)
        gd_client = self.pipeline.gd_client
        rl = getattr(gd_client, "rate_limiter", None)
        if rl is not None and hasattr(rl, "add_listener"):
            rl.add_listener(self._emit_api_quota)
            if hasattr(gd_client, "get_quota_status"):
                used, lim, cd = gd_client.get_quota_status()
                self._on_api_quota_updated(used, lim, cd)
            elif hasattr(rl, "get_status"):
                used, lim, cd = rl.get_status()
                self._on_api_quota_updated(used, lim, cd)
        if hasattr(gd_client, "add_health_listener"):
            gd_client.add_health_listener(self._emit_api_health)
            if hasattr(gd_client, "get_service_health"):
                h_state, h_reason = gd_client.get_service_health()
                self._on_api_health_updated(h_state, h_reason)

        if os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen":
            QTimer.singleShot(800, self._schedule_output_dir_refresh)

        self._startup_update_timer = QTimer(self)
        self._startup_update_timer.setSingleShot(True)
        self._startup_update_timer.timeout.connect(lambda: self.check_for_updates_async(silent=True))
        if (
            settings.check_update_on_startup
            and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        ):
            self._startup_update_timer.start(2500)

    # --- Worker Delegation Properties ---

    @property
    def _active_worker(self) -> Any:
        return self._workers.active_worker

    @_active_worker.setter
    def _active_worker(self, value: Any) -> None:
        self._workers.active_worker = value

    @property
    def _update_check_worker(self) -> Any:
        return self._workers.update_worker

    @_update_check_worker.setter
    def _update_check_worker(self, value: Any) -> None:
        self._workers.update_worker = value

    @property
    def _job_seq(self) -> int:
        return self._workers.job_seq

    @_job_seq.setter
    def _job_seq(self, value: int) -> None:
        self._workers.job_seq = value

    # --- Background Job Orchestration ---

    def _effective_inspector_mode(self) -> str:
        """Return the active workspace owning the right-hand inspector (`queue` preserves previous page's inspector)."""
        if self._mode == "queue":
            return self._inspector_owner_mode if self._inspector_owner_mode in ("gd", "local", "batch") else "gd"
        return self._mode

    def _sync_progress_widgets(self, cur: int, tot: int, *, target: str = "both") -> None:
        """Keep footer progress bar + percentage and status-bar progress fallback in sync."""
        is_indet = tot <= 0
        if is_indet:
            pct_text = ""
        else:
            pct = max(0, min(100, int(round((cur / tot) * 100))))
            pct_text = f"{pct}%"

        pairs: list[tuple[Any, Any]] = []
        if target in ("both", "footer"):
            pairs.append((self.progress_bar, self.progress_pct_label))
        if target in ("both", "status"):
            pairs.append((self.status_progress_bar, self.status_progress_pct_label))
        for bar, lbl in pairs:
            if is_indet:
                bar.setRange(0, 0)
                bar.setValue(0)
            else:
                bar.setRange(0, tot)
                bar.setValue(max(0, min(tot, cur)))
            lbl.setText(pct_text)
            lbl.setVisible(not is_indet)

    def _is_active_queue_download(self, busy: bool | None = None) -> bool:
        if busy is False:
            return False
        if busy is True:
            return bool(self._queue_job_active or self._active_job_kind == "queue" or self._workers.is_active_queue_job)
        return bool(self._queue_job_active or self._workers.is_active_queue_job)

    def _sync_active_pause_controls(self) -> None:
        paused = self._workers.is_active_paused()
        pal = getattr(self, "_palette", None)
        col = (pal.accent if paused else pal.muted) if pal is not None else "#98989F"
        icon = make_icon("play" if paused else "pause", col, size=13)
        tip = "繼續下載" if paused else "暫停下載"
        if hasattr(self, "footer_pause_btn"):
            self.footer_pause_btn.setIcon(icon)
            self.footer_pause_btn.setToolTip(tip)
        if hasattr(self, "status_pause_btn"):
            self.status_pause_btn.setIcon(icon)
            self.status_pause_btn.setToolTip(tip)

    def _toggle_active_download_pause(self) -> None:
        if self._active_job_kind != "gd_export" or not self._workers.is_foreground_busy():
            return
        paused = self._workers.toggle_active_pause()
        self._sync_active_pause_controls()
        q_item = self._direct_export_queue_item
        if q_item is not None:
            q_item.status = "已暫停" if paused else "下載中..."
            if paused:
                q_item.speed_bps = 0.0
            q_idx = next((i for i, it in enumerate(self._gd_queue) if it.task_id == q_item.task_id), -1)
            if q_idx >= 0:
                self._on_gd_queue_item_updated(q_idx, q_item)
        if paused:
            self._on_speed_changed(0.0)
            self.status_label.setText("下載已暫停")
        else:
            self.status_label.setText("已繼續下載")

    def _sync_progress_visibility(self, busy: bool | None = None) -> None:
        fg_busy = self._foreground_busy if busy is None else bool(busy and not (self._active_job_kind == "queue" and not self._workers.is_foreground_busy()))
        q_busy = self._is_active_queue_download()
        inspector_visible = not self._inspector_hidden_by_user
        show_in_footer = bool(fg_busy and inspector_visible)
        show_in_status = bool((fg_busy and not inspector_visible) or (q_busy and not fg_busy))
        show_status_cancel = bool(
            (fg_busy and not show_in_footer)
            or (q_busy and not fg_busy and self._mode != "queue")
        )
        can_pause_fg = bool(fg_busy and self._active_job_kind == "gd_export")
        show_footer_pause = bool(show_in_footer and can_pause_fg)
        show_status_pause = bool(show_status_cancel and can_pause_fg and not show_in_footer)
        self.footer_progress_wrap.setVisible(show_in_footer)
        self.progress_bar.setVisible(show_in_footer)
        if hasattr(self, "footer_pause_btn"):
            self.footer_pause_btn.setVisible(show_footer_pause)
            self.footer_pause_btn.setEnabled(show_footer_pause)
        if hasattr(self, "footer_cancel_btn"):
            self.footer_cancel_btn.setVisible(show_in_footer)
            self.footer_cancel_btn.setEnabled(show_in_footer)
        self.status_progress_wrap.setVisible(show_in_status)
        if hasattr(self, "status_pause_btn"):
            self.status_pause_btn.setVisible(show_status_pause)
            self.status_pause_btn.setEnabled(show_status_pause)
        self.cancel_btn.setVisible(show_status_cancel)
        self.cancel_btn.setEnabled(show_status_cancel)
        if hasattr(self, "_status_prog_sep"):
            self._status_prog_sep.setVisible(show_in_status)
        if hasattr(self, "_status_cancel_sep"):
            self._status_cancel_sep.setVisible(show_status_cancel)
        if hasattr(self, "gd_queue_bar"):
            self.gd_queue_bar.setVisible(self._effective_inspector_mode() == "gd" and not show_in_footer)
        if can_pause_fg:
            self._sync_active_pause_controls()

    def _sync_queue_controls_enabled(self, q_busy: bool) -> None:
        self.queue_start_btn.setEnabled(not q_busy and self._has_pending_queue_items())
        self._sync_queue_start_button(busy=q_busy)
        self.queue_retry_failed_btn.setEnabled(not q_busy and self._has_failed_queue_items())
        self.queue_clear_done_btn.setEnabled(not q_busy and self._has_done_queue_items())
        self.queue_clear_all_btn.setEnabled(not q_busy and bool(self._gd_queue))

    def _set_queue_busy(self, q_busy: bool, status_text: str | None = None) -> None:
        self._queue_job_active = bool(q_busy)
        self._sync_queue_controls_enabled(self._queue_job_active)
        self._sync_progress_visibility()
        if not q_busy and not self._foreground_busy:
            self._on_speed_changed(0.0)
        if status_text is not None:
            self.status_label.setText(status_text)

    def _set_busy(self, busy: bool, status_text: str | None = None) -> None:
        self._foreground_busy = bool(busy)
        self.search_btn.setEnabled(not busy)
        self.gd_search_box.icon_btn.setEnabled(not busy)
        self.local_search_btn.setEnabled(not busy)
        if hasattr(self, "gd_retry_btn"):
            has_gd_q = bool(self.search_input.text().strip()) or self._last_gd_search is not None
            self.gd_retry_btn.setEnabled(not busy and has_gd_q)
        if hasattr(self, "local_retry_btn"):
            self.local_retry_btn.setEnabled(not busy and self._local_audio_path is not None)
        self.batch_match_btn.setEnabled(not busy and bool(self._batch_items))
        has_failed = any(_batch_item_state(it) == "failed" for it in self._batch_items)
        self.batch_retry_failed_btn.setEnabled(not busy and has_failed)
        self.batch_select_all_btn.setEnabled(not busy and bool(self._batch_items))
        self.batch_recursive_cb.setEnabled(not busy)
        self.pick_folder_btn.setEnabled(not busy)
        self._sync_lyrics_action_buttons()
        self.queue_add_btn.setEnabled(bool(self._candidates))
        q_busy = self._is_active_queue_download()
        self._sync_queue_controls_enabled(q_busy)
        self._sync_progress_visibility(busy)
        if busy:
            self.export_btn.setEnabled(False)
        else:
            self._update_export_enabled()
            if not q_busy:
                self._on_speed_changed(0.0)
        if status_text is not None:
            self.status_label.setText(status_text)

    def _on_speed_changed(self, bps: float) -> None:
        self._last_speed_bps = max(0.0, float(bps))
        if bps <= 0.0:
            self.speed_label.setText("↓ 0 B/s")
            self._set_widget_prop(self.speed_label, "idle", "true")
        else:
            self.speed_label.setText(f"↓ {format_speed(bps)}")
            self._set_widget_prop(self.speed_label, "idle", "false")

    def _cancel_queue_task(self) -> None:
        if self._workers.cancel_queue() or self._queue_job_active:
            self._sync_progress_widgets(0, 100, target="status")
            self._set_queue_busy(False, "已停止佇列下載")
            self._handle_queue_cancelled()

    def _cancel_active_task(self) -> None:
        if self._workers.cancel_active():
            self._clear_probing_track_keys()
            job_kind = self._active_job_kind
            self._active_job_kind = None
            self._on_search_aborted(self._searching_mode)
            self._sync_progress_widgets(0, 100, target="footer" if self._queue_job_active else "both")
            self._set_busy(False, "已取消")
            if job_kind in ("batch_match", "batch_retry", "batch_export", "batch_rematch"):
                self._handle_batch_cancelled(job_kind)
            elif job_kind == "gd_export" and self._direct_export_queue_item is not None:
                q_item = self._direct_export_queue_item
                self._direct_export_queue_item = None
                q_item.status = "已取消"
                q_item.speed_bps = 0.0
                self._persist_queue()
                self._refresh_queue_table()
                self._finalize_direct_export_indicators()
            return
        if self._is_active_queue_download():
            self._cancel_queue_task()

    def _finalize_direct_export_indicators(self) -> None:
        if not self._is_active_queue_download():
            tb = getattr(self, "_taskbar_progress", None)
            if tb is not None:
                tb.clear(self)
            qbar = getattr(self, "queue_stage_bar", None)
            if qbar is not None:
                qbar.reset()
                qbar.setVisible(False)

    def _schedule_tray_sleep_if_idle(self) -> None:
        if not self.isVisible() and not self._is_closing and not self._workers.is_busy():
            self._tray_sleep_timer.start(2500)

    def _launch_worker(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None] | None = None,
        status_text: str,
        use_worker_callbacks: bool = False,
        use_status_callback: bool = False,
        use_cancel_callback: bool = False,
        use_pause_callback: bool = False,
        use_item_callback: bool = False,
        use_speed_callback: bool = False,
        is_queue_job: bool = False,
        job_kind: str | None = None,
        suppress_error_dialog: bool = False,
        **extra_kwargs: Any,
    ) -> None:
        self._clear_probing_track_keys()

        def _target() -> str:
            if is_queue_job:
                return "status"
            return "footer" if self._queue_job_active else "both"

        if not is_queue_job:
            self._active_job_kind = job_kind
        self._sync_progress_widgets(0, 100 if use_worker_callbacks else 0, target=_target())
        if is_queue_job:
            self._set_queue_busy(True, status_text)
        else:
            self._set_busy(True, status_text)

        def _done(res: Any) -> None:
            if not is_queue_job:
                self._active_job_kind = None
            self._sync_progress_widgets(100, 100, target=_target())
            if is_queue_job:
                self._set_queue_busy(False)
            else:
                self._set_busy(False)
            on_success(res)
            self._schedule_tray_sleep_if_idle()

        def _err(msg: str) -> None:
            prev_kind = self._active_job_kind
            if not is_queue_job:
                self._active_job_kind = None
            self._sync_progress_widgets(0, 100, target=_target())
            if is_queue_job:
                self._set_queue_busy(False, f"失敗：{msg}")
            else:
                self._set_busy(False, f"失敗：{msg}")
                if prev_kind == "gd_export" and self._direct_export_queue_item is not None:
                    q_item = self._direct_export_queue_item
                    self._direct_export_queue_item = None
                    q_item.speed_bps = 0.0
                    if "已取消" in msg:
                        q_item.status = "待下載" if self._closing_preserve_parts.is_set() else "已取消"
                    else:
                        q_item.error = msg
                        q_item.status = f"失敗：{msg}"
                    self._persist_queue()
                    self._refresh_queue_table()
                    self._finalize_direct_export_indicators()
            if on_error is not None:
                on_error(msg)
            if "已取消" not in msg and not suppress_error_dialog:
                QMessageBox.warning(self, "操作失敗", msg)
            self._schedule_tray_sleep_if_idle()

        raw_progress = [0, 0]

        def _on_prog_bytes(done_bytes: int, total_bytes: int) -> None:
            raw_progress[0] = max(0, int(done_bytes))
            raw_progress[1] = max(0, int(total_bytes))

        def _on_prog(cur: int, tot: int) -> None:
            self._sync_progress_widgets(cur, tot, target=_target())
            raw_done, raw_tot = raw_progress[0], raw_progress[1]
            if (
                not is_queue_job
                and use_speed_callback
                and raw_tot > 0
                and 0 < raw_done < raw_tot
                and self._last_speed_bps > 1.0
                and not self._workers.is_active_paused()
            ):
                eta = format_eta(raw_tot - raw_done, self._last_speed_bps)
                if eta:
                    pct = max(0, min(100, int(round((raw_done / raw_tot) * 100))))
                    self.status_label.setText(f"下載中 {pct}% · {eta}")

        def _dispatch_item(row: int, item: Any) -> None:
            if isinstance(item, GDQueueItem):
                self._on_gd_queue_item_updated(row, item)
            else:
                self._on_batch_item_updated(row, item)

        self._workers.launch(
            fn,
            *args,
            on_success=_done,
            on_error=_err,
            on_status=self.status_label.setText,
            on_progress=_on_prog,
            on_progress_bytes=_on_prog_bytes if use_worker_callbacks else None,
            on_item=_dispatch_item if use_item_callback else None,
            on_speed=self._on_speed_changed if use_speed_callback else None,
            bind_status=(use_worker_callbacks or use_status_callback),
            bind_progress=use_worker_callbacks,
            bind_cancel=(use_worker_callbacks or use_cancel_callback),
            bind_pause=use_pause_callback,
            bind_item=use_item_callback,
            bind_speed=use_speed_callback,
            is_queue_job=is_queue_job,
            **extra_kwargs,
        )

    # --- Export ---

    def _trigger_export(self) -> None:
        eff_mode = self._effective_inspector_mode()
        if eff_mode == "batch":
            checked_count = sum(1 for it in self._batch_items if it.checked)
            if checked_count == 0:
                return
            self._sync_right_pane_to_active_batch_item()
            if self.settings.local_overwrite_in_place:
                ans = QMessageBox.question(
                    self,
                    "確認批量覆寫原檔",
                    f"即將直接覆寫 {checked_count} 個原始音檔的標籤、封面與歌詞。\n確定繼續？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
                self.audio_player.stop_sync()
            folder_name = self._batch_folder.name if self._batch_folder else ""
            self._launch_worker(
                self.pipeline.run_batch_export,
                self._batch_items,
                folder_name,
                on_success=self._on_batch_export_finished,
                status_text=f"正在批量處理 {checked_count} 首音檔...",
                use_worker_callbacks=True,
                use_item_callback=True,
                job_kind="batch_export",
            )
            return

        bundle = self._current_bundle
        if bundle is None:
            return

        if bundle.local_audio_path is not None and self.settings.local_overwrite_in_place:
            ans = QMessageBox.question(
                self,
                "確認覆寫原檔",
                f"即將直接覆寫原始音檔的標籤與封面：\n{bundle.local_audio_path}\n確定繼續？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        # Snapshot UI state on main thread before entering background worker
        cover = self._current_cover
        title = self.title_edit.text().strip()
        artist = self.artist_edit.text().strip()
        album = self.album_edit.text().strip()
        track_number = self.track_num_edit.text().strip()
        year = self.year_edit.text().strip()
        album_artist = self.album_artist_edit.text().strip()
        lyrics = self.lyrics_edit.toPlainText()
        cached_preview_file: Path | None = None
        is_gd_download = bundle.local_audio_path is None
        q_idx = -1
        q_item: GDQueueItem | None = None
        if is_gd_download:
            tr = bundle.selected_track
            key = PreviewAudioCache.make_key(tr.source, tr.id, self.settings.gd_audio_br)
            cached_preview_file = self.preview_cache.get(key)
            cand_pool = (
                list(self._workspace_states["gd"].candidates)
                if (self._mode != "gd" and self._workspace_states["gd"].candidates)
                else list(self._candidates)
            )
            q_idx, q_item = self._upsert_direct_export_queue_item(
                bundle,
                cover=cover,
                candidates=cand_pool,
                title=title,
                artist=artist,
                album=album,
                track_number=track_number,
                year=year,
                album_artist=album_artist,
                lyrics=(
                    ""
                    if (self._lyrics_cleared or self.settings.lyrics_style == LyricsStyle.NONE)
                    else (lyrics if (bundle.lyrics is not None or lyrics.strip()) else None)
                ),
            )
            self._direct_export_queue_item = q_item
        else:
            self._direct_export_queue_item = None

        def _run_export(
            status_cb: Any = None,
            progress_cb: Any = None,
            speed_cb: Any = None,
            cancel_event: Any = None,
            pause_event: Any = None,
            item_cb: Any = None,
        ) -> Path | None:
            q_tracker = SpeedTracker()

            def _sync_prog(done_bytes: int, total_bytes: int | None) -> None:
                if progress_cb:
                    progress_cb(done_bytes, total_bytes)
                if q_item is not None:
                    q_item.downloaded_bytes = done_bytes
                    if total_bytes and total_bytes > 0:
                        q_item.total_bytes = total_bytes
                        q_item.progress = max(5, min(90, int(done_bytes * 90 / total_bytes)))
                    q_item.speed_bps = q_tracker.update(done_bytes)
                    q_item.status = "下載中..."
                    if item_cb is not None:
                        item_cb(q_idx, q_item)

            def _sync_status(msg: str) -> None:
                if status_cb:
                    status_cb(msg)
                if q_item is not None and ("內嵌" in msg or "封裝" in msg):
                    q_item.status = "封面／歌詞封裝..."
                    q_item.speed_bps = 0.0
                    q_item.progress = max(q_item.progress, 92)
                    if item_cb is not None:
                        item_cb(q_idx, q_item)

            def _on_pause_change(paused: bool) -> None:
                if q_item is not None:
                    q_tracker.reset()
                    q_item.status = "已暫停" if paused else "下載中..."
                    if paused:
                        q_item.speed_bps = 0.0
                    if item_cb is not None:
                        item_cb(q_idx, q_item)

            try:
                export_kwargs: dict[str, Any] = {
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "lyrics": lyrics,
                    "cover": cover,
                    "track_number": track_number,
                    "year": year,
                    "album_artist": album_artist,
                    "progress_cb": _sync_prog if (progress_cb or q_item is not None) else None,
                    "status_cb": _sync_status if (status_cb or q_item is not None) else None,
                    "speed_cb": speed_cb,
                    "cancel_event": cancel_event,
                    "pre_downloaded_path": cached_preview_file,
                }
                if is_gd_download and getattr(self.pipeline.export_bundle, "__func__", None) is MusicPipeline.export_bundle:
                    export_kwargs["pause_event"] = pause_event
                    export_kwargs["on_pause_change"] = _on_pause_change
                    if q_item is not None and q_item.task_id:
                        export_kwargs["resume_key"] = q_item.task_id
                        export_kwargs["preserve_part_event"] = self._closing_preserve_parts
                out = self.pipeline.export_bundle(bundle, **export_kwargs)
                if q_item is not None:
                    q_item.output_path = out
                    q_item.progress = 100
                    q_item.speed_bps = 0.0
                    q_item.error = ""
                    q_item.status = "已完成"
                    if item_cb is not None:
                        item_cb(q_idx, q_item)
                return out
            except OutputSkippedError as exc:
                if q_item is not None:
                    q_item.output_path = exc.existing_path
                    q_item.progress = 100
                    q_item.speed_bps = 0.0
                    q_item.error = ""
                    q_item.status = "已跳過（檔案已存在）"
                    if item_cb is not None:
                        item_cb(q_idx, q_item)
                return None
            except DownloadCancelledError:
                if q_item is not None:
                    q_item.speed_bps = 0.0
                    q_item.status = "待下載" if self._closing_preserve_parts.is_set() else "已取消"
                    if item_cb is not None:
                        item_cb(q_idx, q_item)
                raise

        # Only stop preview when overwriting a local audio file that Windows may currently hold open
        if bundle.local_audio_path is not None and self.settings.local_overwrite_in_place:
            self.audio_player.stop_sync()
        self._launch_worker(
            _run_export,
            on_success=self._on_export_finished,
            status_text="準備下載並內嵌輸出...",
            use_worker_callbacks=True,
            use_pause_callback=is_gd_download,
            use_item_callback=is_gd_download,
            use_speed_callback=True,
            job_kind="gd_export" if is_gd_download else "local_export",
        )

    def _on_export_finished(self, out_path: Path | None) -> None:
        had_q = self._direct_export_queue_item is not None
        self._direct_export_queue_item = None
        if had_q:
            self._persist_queue()
            self._refresh_queue_table()
            self._finalize_direct_export_indicators()
        if out_path is None:
            self.status_label.setText("已跳過：輸出位置已有同名檔案")
            self.toast.show_toast("同名檔案已存在，依設定跳過輸出", level="warning")
            return
        self.status_label.setText(f"完成：{out_path}")
        self.toast.show_toast(f"輸出完成：{out_path.name}", level="success")
        self._notify_tray("輸出完成", out_path.name)
        self._schedule_output_dir_refresh(force=True)

    def _on_batch_export_finished(self, result: tuple[int, int, Path]) -> None:
        ok, failed, _ = result
        self._schedule_output_dir_refresh(force=True)
        for item in self._batch_items:
            st = _batch_item_state(item)
            if st in ("done", "failed"):
                item.checked = False
        self._populate_batch_table()
        self._update_batch_counts()
        self._update_export_enabled()
        msg = f"批量完成：成功 {ok} 首，失敗 {failed} 首"
        self.status_label.setText(msg)
        self.toast.show_toast(msg, level="success" if failed == 0 else "warning")
        self._notify_tray("批量輸出完成", msg)

    # --- Software Updates & Window Lifecycle ---

    def check_for_updates_async(
        self,
        *,
        silent: bool = False,
        repo_override: str | None = None,
        on_status: Callable[[str], None] | None = None,
    ) -> None:
        """Check GitHub Releases in a dedicated background thread without cancelling audio jobs."""
        if self._is_closing:
            return
        from ..updater import (
            STARTUP_UPDATE_COOLDOWN_SEC,
            ReleaseInfo,
            check_for_updates,
            resolve_update_repo,
        )

        raw_repo = repo_override if repo_override is not None else self.settings.github_repo
        repo = resolve_update_repo(raw_repo, get_app_root())
        if not repo:
            msg = "請先填寫 GitHub 儲存庫（owner/repo）"
            if on_status is not None:
                on_status(msg)
            if not silent:
                self.toast.show_toast("請先於「設定 → 關於」設定更新儲存庫", level="info")
            return

        def _on_checked(res: Any) -> None:
            if self._is_closing:
                return
            has_upd, rel, msg = res
            if on_status is not None:
                on_status(msg)
            if has_upd and isinstance(rel, ReleaseInfo):
                self._latest_release = rel
                self.status_update_pill.setText(f"v{rel.version}")
                self.status_update_pill.setIcon(make_icon("arrow_up_circle", self._palette.accent, size=14))
                self.status_update_pill.setVisible(True)
                if hasattr(self, "_status_update_sep"):
                    self._status_update_sep.setVisible(True)
                if not silent:
                    self._open_latest_update_dialog()
                elif rel.version != self.settings.skipped_update_version:
                    self.toast.show_toast(
                        f"發現新版本 v{rel.version}，點擊立即更新",
                        level="info",
                        duration_ms=6000,
                        on_click=self._open_latest_update_dialog,
                    )
            elif not silent:
                self.toast.show_toast(msg, level="info")
            elif rel is None and msg:
                _LOGGER.warning("啟動自動檢查更新未取得版本資訊: %s", msg)

        def _on_check_err(err: str) -> None:
            if self._is_closing:
                return
            if on_status is not None:
                on_status(f"檢查失敗：{err}")
            if not silent:
                self.toast.show_toast(f"檢查更新失敗：{err}", level="warning")
            else:
                _LOGGER.warning("啟動自動檢查更新失敗: %s", err)

        self._workers.launch_update_check(
            check_for_updates,
            repo,
            APP_VERSION,
            cooldown_sec=STARTUP_UPDATE_COOLDOWN_SEC if silent else 0.0,
            on_success=_on_checked,
            on_error=_on_check_err,
        )

    def _open_latest_update_dialog(self) -> None:
        if self._latest_release is None:
            return
        from .dialogs import UpdateDialog

        dlg = UpdateDialog(
            self._latest_release,
            self._palette,
            current_version=APP_VERSION,
            app_root=get_app_root(),
            on_skip_version=lambda ver: self._save_persisted_settings(skipped_update_version=ver),
            on_restart_requested=self._quit_completely,
            parent=self,
        )
        dlg.exec()

    def _prompt_close_behavior(
        self,
        *,
        has_active_task: bool,
        show_remember: bool = True,
    ) -> tuple[CloseBehavior | None, bool]:
        if self.isMinimized() or not self.isVisible() or not self.isActiveWindow():
            bring_window_to_front(self)
            app = QApplication.instance()
            if app is not None:
                app.processEvents()
        from .dialogs import CloseConfirmDialog

        dlg = CloseConfirmDialog(
            self._palette,
            has_active_task=has_active_task,
            show_remember=show_remember,
            default_behavior=CloseBehavior.MINIMIZE_TO_TRAY,
            parent=self,
        )
        QTimer.singleShot(0, lambda d=dlg: bring_window_to_front(d))
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None, False
        return dlg.selected_behavior, dlg.remember_choice

    def closeEvent(self, event: Any) -> None:
        tray_ready = self._tray_icon is not None and self._tray_icon.isVisible()
        if not self._force_quit and tray_ready:
            has_active = self._workers.is_busy()
            behavior = self.settings.close_behavior

            if behavior == CloseBehavior.ASK or (behavior == CloseBehavior.EXIT and has_active):
                chosen, remember = self._prompt_close_behavior(
                    has_active_task=has_active,
                    show_remember=(behavior == CloseBehavior.ASK),
                )
                if chosen is None:
                    event.ignore()
                    return
                if remember and behavior == CloseBehavior.ASK:
                    self._save_persisted_settings(close_behavior=chosen)
                behavior = chosen

            if behavior == CloseBehavior.MINIMIZE_TO_TRAY:
                event.ignore()
                self.hide()
                self._tray_sleep_timer.start(2500)
                if not self._tray_notified_once:
                    self._tray_notified_once = True
                    self._tray_icon.showMessage(
                        "Music Toolbox",
                        "已縮小至系統匣，點擊圖標還原",
                        QSystemTrayIcon.MessageIcon.Information,
                        2500,
                    )
                return

        if self._is_closing:
            super().closeEvent(event)
            return
        self._is_closing = True
        app_inst = QApplication.instance()
        click_filter = getattr(self, "_click_outside_filter", None)
        if isinstance(app_inst, QApplication) and click_filter is not None:
            if hasattr(click_filter, "uninstall_from"):
                click_filter.uninstall_from(app_inst)
            else:
                app_inst.removeEventFilter(click_filter)
        tip_styler = getattr(self, "_tooltip_styler", None)
        if app_inst is not None and tip_styler is not None:
            app_inst.removeEventFilter(tip_styler)
        if hasattr(self, "now_playing_label_btn"):
            self.now_playing_label_btn.set_running(False)
        if hasattr(self, "lyrics_view") and hasattr(self.lyrics_view, "stop_timers"):
            self.lyrics_view.stop_timers()

        self._startup_update_timer.stop()
        self._tray_sleep_timer.stop()
        self._quota_decay_timer.stop()
        self._hide_search_history_popup()
        self._adaptive_theme_timer.stop()
        if hasattr(self, "toast") and hasattr(self.toast, "_timer"):
            self.toast._timer.stop()
        if hasattr(self, "api_quota_capsule") and hasattr(self.api_quota_capsule, "_tick_timer"):
            self.api_quota_capsule._tick_timer.stop()
        for pbar in (getattr(self, "progress_bar", None), getattr(self, "status_progress_bar", None)):
            if pbar is not None and hasattr(pbar, "_indet_timer"):
                pbar._indet_timer.stop()
        is_max = bool(self.isMaximized())
        geo = self.normalGeometry() if is_max else self.geometry()
        insp_w = (
            self.inspector_pane.width()
            if (self.inspector_pane.isVisible() and self.inspector_pane.width() >= 420)
            else self._saved_inspector_width
        )
        self._save_persisted_settings(
            window_width=max(1080, geo.width()),
            window_height=max(720, geo.height()),
            window_maximized=is_max,
            inspector_width=max(420, min(900, int(insp_w))),
        )
        self._closing_preserve_parts.set()
        for anim_attr in ("_sidebar_anim", "_inspector_anim", "_more_tags_anim"):
            anim = getattr(self, anim_attr, None)
            if anim is not None:
                anim.stop()
                setattr(self, anim_attr, None)
        audio_closed = bool(self.audio_player.close())
        self.preview_cache.cancel_inflight()
        workers_closed = bool(self._workers.shutdown())
        self._persist_queue()
        self._had_lingering_workers = not (audio_closed and workers_closed)
        if self._tray_icon is not None:
            self._tray_icon.hide()
            if hasattr(self._tray_icon, "setContextMenu"):
                self._tray_icon.setContextMenu(None)
            if hasattr(self._tray_icon, "deleteLater"):
                self._tray_icon.deleteLater()
            self._tray_icon = None
        if self._tray_menu is not None:
            self._tray_menu.close()
            if hasattr(self._tray_menu, "deleteLater"):
                self._tray_menu.deleteLater()
            self._tray_menu = None
        rl = getattr(self.pipeline.gd_client, "rate_limiter", None)
        if rl is not None and hasattr(rl, "remove_listener"):
            rl.remove_listener(self._emit_api_quota)
        if hasattr(self.pipeline.gd_client, "remove_health_listener"):
            self.pipeline.gd_client.remove_health_listener(self._emit_api_health)
        self._taskbar_progress.clear(self)
        self._taskbar_progress.release()
        self.pipeline.close()
        self.preview_cache.clear(close=True)
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _emit_api_quota(self, used: int, limit: int, cooldown_sec: float) -> None:
        try:
            self._api_quota_changed.emit(int(used), int(limit), float(cooldown_sec))
        except RuntimeError:
            pass

    def _schedule_quota_decay(self) -> float:
        gd_client = getattr(self.pipeline, "gd_client", None)
        next_sec = 0.0
        if gd_client is not None and hasattr(gd_client, "get_quota_next_release_sec"):
            next_sec = max(0.0, float(gd_client.get_quota_next_release_sec()))
        elif gd_client is not None:
            rl = getattr(gd_client, "rate_limiter", None)
            if rl is not None and hasattr(rl, "next_release_sec"):
                next_sec = max(0.0, float(rl.next_release_sec()))
        if next_sec > 0.0 and not self._is_closing and not self._in_tray_sleep:
            delay_ms = int(min(305.0, max(0.5, next_sec + 0.25)) * 1000)
            self._quota_decay_timer.start(delay_ms)
        else:
            self._quota_decay_timer.stop()
        return next_sec

    def _refresh_api_quota_from_limiter(self) -> None:
        if self._is_closing:
            return
        gd_client = getattr(self.pipeline, "gd_client", None)
        if gd_client is None:
            return
        if hasattr(gd_client, "get_quota_status"):
            used, lim, cd = gd_client.get_quota_status()
            self._on_api_quota_updated(used, lim, cd)
        else:
            rl = getattr(gd_client, "rate_limiter", None)
            if rl is not None and hasattr(rl, "get_status"):
                used, lim, cd = rl.get_status()
                self._on_api_quota_updated(used, lim, cd)

    def _on_api_quota_updated(self, used: int, limit: int, cooldown_sec: float) -> None:
        next_sec = self._schedule_quota_decay()
        cap = getattr(self, "api_quota_capsule", None)
        if cap is not None:
            cap.update_quota(used, limit, cooldown_sec, next_release_sec=next_sec)

    def _emit_api_health(self, state: str, reason: str) -> None:
        try:
            self._api_health_changed.emit(str(state), str(reason))
        except RuntimeError:
            pass

    def _on_api_health_updated(self, state: str, reason: str) -> None:
        cap = getattr(self, "api_quota_capsule", None)
        if cap is not None and hasattr(cap, "set_service_health"):
            cap.set_service_health(state, reason)

    def _recheck_gd_connection(self) -> None:
        """Manually probe GD API availability when user clicks the degraded/offline status capsule."""
        if self._is_closing:
            return
        cap = getattr(self, "api_quota_capsule", None)
        if cap is not None and hasattr(cap, "set_checking"):
            cap.set_checking(True)
        self.status_label.setText("正在重測 GD API 連線...")

        def _finish_checking() -> None:
            if cap is not None and hasattr(cap, "set_checking"):
                cap.set_checking(False)

        def _on_ok(res: Any) -> None:
            if self._is_closing:
                return
            ok, msg = res
            _finish_checking()
            if ok:
                self._on_api_health_updated("ok", "")
                self.status_label.setText(msg)
                self.toast.show_toast(msg, level="success", duration_ms=4000)
                if self._mode == "gd" and self._gd_last_error:
                    self._retry_gd_search()
                elif self._mode == "local" and self._local_last_error:
                    self._retry_local_match()
            else:
                h_state, h_reason = (
                    self.pipeline.gd_client.get_service_health()
                    if hasattr(self.pipeline.gd_client, "get_service_health")
                    else ("offline", msg)
                )
                self._on_api_health_updated(h_state if h_state != "ok" else "offline", h_reason or msg)
                self.status_label.setText(f"重測仍異常：{msg}")
                self.toast.show_toast(f"仍無法連線：{msg}", level="warning", duration_ms=4500)
                if self._mode == "gd" and not self._candidates:
                    self._gd_last_error = msg
                    self._sync_mode_ui()
                elif self._mode == "local" and self._local_audio_path is not None and not self._candidates:
                    self._local_last_error = msg
                    self._sync_mode_ui()

        def _on_err(err: str) -> None:
            if self._is_closing:
                return
            _finish_checking()
            self._on_api_health_updated("offline", err)
            self.status_label.setText(f"GD 連線重測失敗：{err}")
            self.toast.show_toast(f"仍無法連線：{err}", level="warning", duration_ms=4500)

        started = self._workers.launch_health_check(
            self.pipeline.gd_client.check_connection,
            on_success=_on_ok,
            on_error=_on_err,
        )
        if started is None:
            _finish_checking()

    def _schedule_output_dir_refresh(self, *, force: bool = False) -> None:
        out_dir = Path(self.settings.output_dir)
        if force:
            self._output_dir_index.invalidate()
        self._output_dir_index.refresh_async(
            out_dir,
            force=force,
            on_ready=self._emit_output_index_ready,
        )

    def _emit_output_index_ready(self) -> None:
        try:
            self._output_index_ready.emit()
        except RuntimeError:
            pass

    def _on_output_dir_index_ready(self) -> None:
        if hasattr(self, "_refresh_candidate_duplicate_badges"):
            self._refresh_candidate_duplicate_badges()

    def _enter_tray_deep_sleep(self) -> dict[str, Any]:
        """Release transient caches, idle preview COM buffers, and OS working set while hidden in tray."""
        if self._is_closing or self.isVisible():
            return {"skipped": True}

        self._in_tray_sleep = True
        self._workers.cancel_background_probe()
        self._workers.cancel_preview_refresh()
        self._preview_refreshing_url = False
        self._clear_probing_track_keys()
        self._quota_decay_timer.stop()
        self._adaptive_theme_timer.stop()
        self._hide_search_history_popup()
        if hasattr(self, "now_playing_label_btn"):
            self.now_playing_label_btn.set_running(False)
        if hasattr(self, "lyrics_view") and hasattr(self.lyrics_view, "stop_timers"):
            self.lyrics_view.stop_timers()
        for wrap in (self.cand_table_wrap, self.batch_table_wrap, self.queue_table_wrap):
            if hasattr(wrap, "_skeleton") and hasattr(wrap._skeleton, "_timer"):
                wrap._skeleton._timer.stop()
        for pbar in (self.progress_bar, self.status_progress_bar, self.queue_stage_bar.progress_bar):
            if hasattr(pbar, "stop_animation"):
                pbar.stop_animation()

        audio_released = False
        if self.audio_player.state in ("paused", "stopped", "error"):
            self.audio_player.close()
            audio_released = True
            self.preview_cache.set_protected_path(None)
        keep_preview = {self._playing_cache_key} if (self._playing_cache_key and not audio_released) else set()
        self.preview_cache.trim(keep_keys=keep_preview)

        gd_client = getattr(self.pipeline, "gd_client", None)
        dropped_covers = 0
        dropped_json = 0
        if gd_client is not None and hasattr(gd_client, "trim_memory_caches"):
            keep_keys: set[tuple[Any, ...]] = set()
            if self._current_bundle is not None:
                tr = self._current_bundle.selected_track
                if tr.pic_id:
                    keep_keys.add(("cover", tr.source, tr.pic_id))
            dropped_covers, dropped_json = gd_client.trim_memory_caches(keep_cover_keys=keep_keys)

        dropped_bundles = (
            self.pipeline.trim_memory_caches(keep_bundle=self._current_bundle)
            if hasattr(self.pipeline, "trim_memory_caches")
            else 0
        )

        self._output_dir_index.clear()
        QPixmapCache.clear()
        gc.collect()

        trimmed_ws = False
        if not self._workers.is_busy():
            trimmed_ws = trim_process_working_set()

        return {
            "skipped": False,
            "audio_released": audio_released,
            "dropped_covers": dropped_covers,
            "dropped_json": dropped_json,
            "dropped_bundles": dropped_bundles,
            "trimmed_working_set": trimmed_ws,
        }
