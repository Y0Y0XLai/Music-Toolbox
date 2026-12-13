"""Window chrome controller: sidebar/inspector animations, tray, shortcuts, and theme management."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from typing import Any

from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QTimer, QVariantAnimation, Qt
from PySide6.QtGui import QColor, QCursor, QIcon, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSystemTrayIcon,
    QTextEdit,
    QToolTip,
    QWidget,
)

from ..config import SEARCH_HISTORY_LIMIT, resolve_app_icon_path, save_settings
from ..lyrics_service import parse_line_timestamp_sec
from .icons import (
    make_blank_icon,
    make_color_dot_icon,
    make_icon,
    make_menu_color_dot_icon,
    make_text_check_icon,
)
from .main_window_builders import BRAND_SLOT_WIDTH, NAV_COLLAPSED_WIDTH, NAV_EXPANDED_WIDTH
from .theme_accent import compose_fast_theme_qss
from .theme import (
    ACCENT_COLOR_OPTIONS,
    UNIFIED_THEME_OPTIONS,
    ThemePalette,
    accent_fg_hex,
    build_qt_palette,
    resolve_effective_accent,
    resolve_is_dark,
    resolve_theme_palette,
    theme_id_from_settings,
    theme_label_for_settings,
)
from .widgets import (
    GlobalFocusClickOutsideFilter,
    SearchBox,
    SearchHistoryPopup,
    StyledMenu,
    set_widget_prop,
)
from .win_chrome import apply_windows_titlebar_theme, bring_window_to_front


class _ChromeMixin:
    """Chrome behavior, animations, system tray, shortcuts, and theme application for MainWindow."""

    def _jump_to_new_search(self) -> None:
        self.set_mode("gd")
        self._focus_search_box()

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        if self.inspector_pane.isVisible() and self.inspector_pane.width() > 0:
            self._saved_inspector_width = self.inspector_pane.width()

    def _lock_inspector_width(self, target_w: int) -> None:
        if not self.inspector_pane.isVisible() or target_w <= 0:
            return
        total = self.main_splitter.width() - self.main_splitter.handleWidth()
        if total > target_w + 220:
            self.main_splitter.setSizes([total - target_w, target_w])

    def _should_animate(self, animate: bool | None) -> bool:
        if animate is not None:
            return bool(animate)
        return self.isVisible() and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"

    def _set_sidebar_labels_visible(self, show_labels: bool) -> None:
        if hasattr(self, "_side_vbox"):
            if show_labels:
                self._side_vbox.setContentsMargins(8, 4, 8, 12)
            else:
                self._side_vbox.setContentsMargins(4, 4, 4, 12)
        for btn in self._nav_buttons:
            btn.set_collapsed(not show_labels)

    def _sync_brand_placement(self, sidebar_width: int) -> None:
        """Keep the persistent brand overlay pinned at x=NAV_COLLAPSED_WIDTH and lock the fixed search box."""
        slot_w = max(0, NAV_EXPANDED_WIDTH - int(sidebar_width))
        if hasattr(self, "toolbar_brand_slot"):
            self.toolbar_brand_slot.setFixedWidth(slot_w)
        if hasattr(self, "brand_header_wrap"):
            self.brand_header_wrap.setGeometry(NAV_COLLAPSED_WIDTH, 0, BRAND_SLOT_WIDTH, 48)
            self.brand_header_wrap.raise_()

    def _apply_sidebar_state(self) -> None:
        target_w = NAV_EXPANDED_WIDTH if self._sidebar_expanded else NAV_COLLAPSED_WIDTH
        self.nav_sidebar.setFixedWidth(target_w)
        self._set_sidebar_labels_visible(self._sidebar_expanded)
        self._sync_brand_placement(target_w)

    def _save_persisted_settings(self, **updates: Any) -> None:
        self.settings = replace(self.settings, **updates)
        save_settings(self.settings, path=self._settings_path)

    def toggle_sidebar(self, _checked: bool = False, *, animate: bool | None = None) -> None:
        """Toggle full-height left navigation between expanded (240px) and mini-rail (76px) with zero search/inspector jump."""
        if self._sidebar_anim is not None:
            self._sidebar_anim.stop()
            self._sidebar_anim = None

        kept_w = (
            self.inspector_pane.width()
            if (self.inspector_pane.isVisible() and self.inspector_pane.width() > 0)
            else self._saved_inspector_width
        )
        cur_w = self.nav_sidebar.width()
        self._sidebar_expanded = not self._sidebar_expanded
        target_w = NAV_EXPANDED_WIDTH if self._sidebar_expanded else NAV_COLLAPSED_WIDTH
        self.sidebar_toggle_btn.setChecked(self._sidebar_expanded)
        self.sidebar_toggle_btn.setIcon(
            make_icon("sidebar", self._palette.text if self._sidebar_expanded else self._palette.muted, size=20)
        )

        if self.settings.sidebar_visible != self._sidebar_expanded:
            self._save_persisted_settings(sidebar_visible=self._sidebar_expanded)

        if not self._should_animate(animate) or cur_w == target_w:
            self._apply_sidebar_state()
            cw = self.centralWidget()
            if cw is not None and cw.layout() is not None:
                cw.layout().activate()
            self._lock_inspector_width(kept_w)
            QTimer.singleShot(0, lambda w=kept_w: self._lock_inspector_width(w))
            return

        expanding = target_w > cur_w
        # Keep horizontal layout throughout the slide so nav icons stay locked at x=37px (within 1px of collapsed 38px)
        # instead of jumping to center when collapsing or drifting rightward when expanding.
        if expanding:
            self._set_sidebar_labels_visible(True)

        anim = QVariantAnimation(self)
        anim.setDuration(180)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.setStartValue(cur_w)
        anim.setEndValue(target_w)

        def _on_step(val: Any) -> None:
            w = int(val)
            self.nav_sidebar.setFixedWidth(w)
            self._sync_brand_placement(w)
            self._lock_inspector_width(kept_w)

        def _on_done() -> None:
            if self._sidebar_anim is anim:
                self._sidebar_anim = None
            self._apply_sidebar_state()
            self._lock_inspector_width(kept_w)
            QTimer.singleShot(0, lambda w=kept_w: self._lock_inspector_width(w))

        anim.valueChanged.connect(_on_step)
        anim.finished.connect(_on_done)
        self._sidebar_anim = anim
        anim.start()

    def _animate_inspector_visibility(self, show: bool, *, animate: bool | None = None) -> None:
        was_running = self._inspector_anim is not None
        cur_w = max(0, self.inspector_pane.width()) if self.inspector_pane.isVisible() else 0
        if self._inspector_anim is not None:
            self._inspector_anim.stop()
            self._inspector_anim = None

        self.view_toggle_btn.setChecked(show)
        self.view_toggle_btn.setIcon(
            make_icon("panel_right", self._palette.text if show else self._palette.muted, size=18)
        )
        if not was_running and show == self.inspector_pane.isVisible():
            return

        total = max(0, self.main_splitter.width() - self.main_splitter.handleWidth())
        if not self._should_animate(animate) or total <= 440:
            self.inspector_pane.end_slide(visible=show)
            if show:
                self._lock_inspector_width(self._saved_inspector_width)
                QTimer.singleShot(0, lambda w=self._saved_inspector_width: self._lock_inspector_width(w))
            return

        anim = QVariantAnimation(self)
        anim.setDuration(180)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        if not show:
            if not was_running and cur_w >= 440:
                self._saved_inspector_width = cur_w
            self.inspector_pane.begin_slide(max(cur_w, self._saved_inspector_width))
            anim.setStartValue(cur_w)
            anim.setEndValue(0)

            def _on_close_step(val: Any) -> None:
                w = max(0, int(val))
                self.inspector_pane.setMaximumWidth(w)
                self.main_splitter.setSizes([max(220, total - w), w])

            def _on_close_done() -> None:
                if self._inspector_anim is anim:
                    self._inspector_anim = None
                self.inspector_pane.end_slide(visible=False)

            anim.valueChanged.connect(_on_close_step)
            anim.finished.connect(_on_close_done)
        else:
            target_w = min(self._saved_inspector_width, max(440, total - 240))
            self.inspector_pane.begin_slide(target_w)
            self.inspector_pane.setMaximumWidth(cur_w)
            self.inspector_pane.show()
            self.main_splitter.setSizes([max(220, total - cur_w), cur_w])
            anim.setStartValue(cur_w)
            anim.setEndValue(target_w)

            def _on_open_step(val: Any) -> None:
                w = max(0, int(val))
                self.inspector_pane.setMaximumWidth(w)
                self.main_splitter.setSizes([max(220, total - w), w])

            def _on_open_done() -> None:
                if self._inspector_anim is anim:
                    self._inspector_anim = None
                self.inspector_pane.end_slide(visible=True)
                self._lock_inspector_width(target_w)
                QTimer.singleShot(0, lambda w=target_w: self._lock_inspector_width(w))

            anim.valueChanged.connect(_on_open_step)
            anim.finished.connect(_on_open_done)

        self._inspector_anim = anim
        anim.start()

    def _on_view_button_clicked(self, _checked: bool = False, *, animate: bool | None = None) -> None:
        show = not self.inspector_pane.isVisible()
        self._inspector_hidden_by_user = not show
        self._animate_inspector_visibility(show, animate=animate)
        if hasattr(self, "_sync_progress_visibility"):
            self._sync_progress_visibility()

    # --- System Tray & Shortcuts ---

    def _build_tray_menu(self) -> QMenu:
        """Build concise tray menu ordered consistently with in-app navigation."""
        menu = StyledMenu(self)
        act_main = menu.addAction("主視窗")
        menu.addSeparator()
        act_search = menu.addAction("線上搜尋")
        act_local = menu.addAction("本地補全")
        act_batch = menu.addAction("批次補全")
        act_queue = menu.addAction("下載佇列")
        menu.addSeparator()
        act_output = menu.addAction("開啟輸出資料夾")
        act_settings = menu.addAction("設定")
        act_update = menu.addAction("檢查更新")
        menu.addSeparator()
        act_quit = menu.addAction("退出")

        act_main.triggered.connect(self._restore_from_tray)
        act_search.triggered.connect(self._tray_open_search)
        act_local.triggered.connect(self._tray_open_local)
        act_batch.triggered.connect(self._tray_open_batch)
        act_queue.triggered.connect(self._tray_open_queue)
        act_output.triggered.connect(self._open_output_dir)
        act_settings.triggered.connect(self._tray_open_settings)
        act_update.triggered.connect(self._tray_check_updates)
        act_quit.triggered.connect(self._quit_completely)

        self._tray_actions = [
            (act_main, "app_window"),
            (act_search, "search"),
            (act_local, "music"),
            (act_batch, "folder"),
            (act_queue, "queue"),
            (act_output, "folder_open"),
            (act_settings, "settings"),
            (act_update, "arrow_up_circle"),
            (act_quit, "log_out"),
        ]
        self._tray_menu = menu
        for act, icon_name in self._tray_actions:
            act.setIcon(make_icon(icon_name, self._palette.text, size=14))
        return menu

    def _tray_open_local(self) -> None:
        self._restore_from_tray()
        self.set_mode("local")

    def _tray_open_batch(self) -> None:
        self._restore_from_tray()
        self.set_mode("batch")

    def _tray_open_search(self) -> None:
        self._restore_from_tray()
        self.set_mode("gd")
        self._focus_search_box()

    def _tray_open_queue(self) -> None:
        self._restore_from_tray()
        self.set_mode("queue")

    def _tray_open_settings(self) -> None:
        self._restore_from_tray()
        self._open_settings()

    def _tray_check_updates(self) -> None:
        self._restore_from_tray()
        self.check_for_updates_async(silent=False)

    def _init_tray(self) -> None:
        if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon_path = resolve_app_icon_path()
        icon = QIcon(str(icon_path)) if icon_path is not None else self.windowIcon()
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("Music Toolbox")
        tray.setContextMenu(self._build_tray_menu())
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray_icon = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        if hasattr(self, "_tray_sleep_timer"):
            self._tray_sleep_timer.stop()
        self._in_tray_sleep = False
        bring_window_to_front(self)
        if hasattr(self, "_schedule_output_dir_refresh"):
            self._schedule_output_dir_refresh()
        if hasattr(self, "_refresh_api_quota_from_limiter"):
            self._refresh_api_quota_from_limiter()
        if hasattr(self, "_refresh_now_playing_bar"):
            self._refresh_now_playing_bar()

    def _quit_completely(self) -> None:
        self._force_quit = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _notify_tray(self, title: str, message: str) -> None:
        if (
            self.settings.notify_on_complete
            and self._tray_icon is not None
            and self._tray_icon.isVisible()
            and not self.isActiveWindow()
        ):
            self._tray_icon.showMessage(title, message, QSystemTrayIcon.MessageIcon.Information, 3500)

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+F"), self).activated.connect(self._focus_search_box)
        QShortcut(QKeySequence("Ctrl+B"), self).activated.connect(self.toggle_sidebar)
        QShortcut(QKeySequence("Ctrl+,"), self).activated.connect(self._open_settings)
        QShortcut(QKeySequence("Ctrl+1"), self).activated.connect(lambda: self.set_mode("gd"))
        QShortcut(QKeySequence("Ctrl+2"), self).activated.connect(lambda: self.set_mode("local"))
        QShortcut(QKeySequence("Ctrl+3"), self).activated.connect(lambda: self.set_mode("batch"))
        QShortcut(QKeySequence("Ctrl+4"), self).activated.connect(lambda: self.set_mode("queue"))

        for seq in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(seq), self).activated.connect(
                lambda: self.export_btn.isEnabled() and self._trigger_export()
            )

        for w in (
            self,
            self.candidate_table,
            self.queue_table,
            self.preview_slider,
            self.preview_volume_slider,
            self.cover_label,
            self.lyrics_edit.viewport(),
        ):
            w.installEventFilter(self)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if getattr(self, "_in_tray_sleep", False):
            self._in_tray_sleep = False
            if hasattr(self, "_refresh_api_quota_from_limiter"):
                self._refresh_api_quota_from_limiter()
        apply_windows_titlebar_theme(
            self,
            is_dark=self._is_dark,
            caption_hex=self._palette.chrome,
            text_hex=self._palette.text,
            border_hex=self._palette.hairline,
        )
        if (
            not getattr(self, "_prewarm_started", False)
            and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        ):
            self._prewarm_started = True
            QTimer.singleShot(1500, self._start_backend_prewarm)

    def _start_backend_prewarm(self) -> None:
        """Warm httpx, SSL context, and mutagen during post-startup idle without eager LDDC SQLite I/O."""
        if getattr(self, "_is_closing", False) or self._workers.is_busy():
            return

        def _warm() -> None:
            try:
                from .. import gd_client as _gdc
                from .. import tagger as _tag

                _gdc._ensure_httpx()
                _gdc._get_shared_ssl_context()
                time.sleep(0.05)
                if not getattr(self, "_is_closing", False):
                    _tag._ensure_mutagen_loaded()
            except Exception:
                pass

        threading.Thread(target=_warm, name="StartupPrewarm", daemon=True).start()

    def _setup_search_history_popup(self) -> None:
        self.search_history_popup = SearchHistoryPopup(self)
        self.search_history_popup.query_selected.connect(self._on_search_history_selected)
        self.search_history_popup.query_removed.connect(self._remove_search_history_item)
        self.search_history_popup.clear_all_requested.connect(self._clear_search_history)
        self._history_search_boxes = (self.gd_search_box, self.local_search_box)
        self._all_search_boxes = (
            self.gd_search_box,
            self.local_search_box,
            self.batch_search_box,
            self.queue_search_box,
        )
        for box in self._history_search_boxes:
            box.edit.installEventFilter(self)
            box.edit.textEdited.connect(lambda _txt, b=box: self._refresh_search_history_popup(b, filter_text=True))
            box.edit.textChanged.connect(lambda txt, b=box: self._on_history_edit_text_changed(b, txt))
        self._click_outside_filter = GlobalFocusClickOutsideFilter(self)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            self._click_outside_filter.install_on(app)

    def _on_history_edit_text_changed(self, box: SearchBox, text: str) -> None:
        if self._suppress_history_popup or not box.edit.hasFocus():
            return
        if not text:
            self._refresh_search_history_popup(box, filter_text=False)

    def _filtered_search_history(self, query: str) -> list[str]:
        needle = (query or "").strip().casefold()
        if not needle:
            return list(self.settings.search_history)
        return [item for item in self.settings.search_history if needle in item.casefold()]

    def _refresh_search_history_popup(self, box: SearchBox, *, filter_text: bool = False) -> None:
        if self._suppress_history_popup or not box.isVisible():
            self._hide_search_history_popup()
            return
        items = self._filtered_search_history(box.edit.text()) if filter_text else list(self.settings.search_history)
        self.search_history_popup.show_for(box, items)

    def _hide_search_history_popup(self) -> None:
        popup = getattr(self, "search_history_popup", None)
        if popup is not None and popup.isVisible():
            popup.hide()

    def _on_search_history_selected(self, query: str) -> None:
        anchor = self.search_history_popup.anchor_widget
        target_edit = self.local_search_input if anchor is self.local_search_box else self.search_input
        self._suppress_history_popup = True
        try:
            target_edit.setText(query)
            target_edit.setFocus()
            target_edit.setCursorPosition(len(query))
        finally:
            self._suppress_history_popup = False
        self._hide_search_history_popup()

    def _record_search_history(self, query: str) -> None:
        cleaned = (query or "").strip()
        if not cleaned:
            return
        hist = [cleaned] + [item for item in self.settings.search_history if item != cleaned]
        hist = hist[:SEARCH_HISTORY_LIMIT]
        if hist != self.settings.search_history:
            self._save_persisted_settings(search_history=hist)

    def _remove_search_history_item(self, query: str) -> None:
        hist = [item for item in self.settings.search_history if item != query]
        if hist != self.settings.search_history:
            self._save_persisted_settings(search_history=hist)
        anchor = self.search_history_popup.anchor_widget
        if self.search_history_popup.isVisible() and isinstance(anchor, SearchBox):
            filter_active = bool(anchor.edit.text().strip()) and anchor.edit.isModified()
            self._refresh_search_history_popup(anchor, filter_text=filter_active)

    def _clear_search_history(self) -> None:
        if self.settings.search_history:
            self._save_persisted_settings(search_history=[])
        self._hide_search_history_popup()

    def _history_box_for_edit(self, obj: Any) -> SearchBox | None:
        for box in getattr(self, "_history_search_boxes", ()):
            if obj is box.edit:
                return box
        return None

    def eventFilter(self, obj: Any, event: Any) -> bool:
        etype = event.type()
        if obj is self and etype in (
            QEvent.Type.Move,
            QEvent.Type.Resize,
            QEvent.Type.WindowDeactivate,
            QEvent.Type.Hide,
        ):
            self._hide_search_history_popup()

        history_box = self._history_box_for_edit(obj)
        if history_box is not None:
            if etype == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._refresh_search_history_popup(history_box, filter_text=False)
            elif etype == QEvent.Type.FocusIn:
                self._refresh_search_history_popup(history_box, filter_text=False)
            elif etype == QEvent.Type.FocusOut:
                self._hide_search_history_popup()
            elif etype == QEvent.Type.KeyPress:
                key = event.key()
                if key == Qt.Key.Key_Down:
                    if not self.search_history_popup.isVisible():
                        self._refresh_search_history_popup(history_box, filter_text=False)
                    if self.search_history_popup.isVisible():
                        self.search_history_popup.move_selection(1)
                        return True
                elif key == Qt.Key.Key_Up and self.search_history_popup.isVisible():
                    self.search_history_popup.move_selection(-1)
                    return True
                elif key == Qt.Key.Key_Escape and self.search_history_popup.isVisible():
                    self._hide_search_history_popup()
                    return True
                elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    if self.search_history_popup.isVisible():
                        picked = self.search_history_popup.current_query()
                        self._hide_search_history_popup()
                        if picked:
                            self._on_search_history_selected(picked)
                            return True
                elif key == Qt.Key.Key_Delete and self.search_history_popup.isVisible():
                    picked = self.search_history_popup.current_query()
                    if picked:
                        self._remove_search_history_item(picked)
                        return True
        if obj is self.cover_label and etype == QEvent.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.LeftButton and self._current_cover is not None:
                self._open_cover_lightbox()
                return True

        if obj is self.preview_slider and etype == QEvent.Type.Wheel:
            event.ignore()
            return True

        if obj is self.preview_volume_slider and etype == QEvent.Type.Wheel:
            delta_steps = 1 if event.angleDelta().y() > 0 else -1
            new_val = max(0, min(100, self.preview_volume_slider.value() + delta_steps * 5))
            self.preview_volume_slider.setValue(new_val)
            return True

        if obj is self.lyrics_edit.viewport() and etype == QEvent.Type.MouseButtonRelease:
            if event.button() == Qt.MouseButton.LeftButton and not self.lyrics_edit.textCursor().hasSelection():
                if self._preview_source and self.audio_player.state in ("playing", "paused"):
                    cursor = self.lyrics_edit.cursorForPosition(event.pos())
                    ts = parse_line_timestamp_sec(cursor.block().text())
                    if ts is not None:
                        self._commit_preview_seek(ts)
                        return True

        if etype == QEvent.Type.KeyPress:
            key = event.key()
            if obj is self.queue_table and key == Qt.Key.Key_Delete:
                row = self.queue_table.currentRow()
                if 0 <= row < len(self._gd_queue):
                    self._remove_queue_row(row)
                    return True

            focus = QApplication.focusWidget()
            blocked_types = (
                QLineEdit,
                QPlainTextEdit,
                QTextEdit,
                QAbstractSpinBox,
                QPushButton,
                QCheckBox,
                QComboBox,
            )
            if focus is None or (not isinstance(focus, blocked_types) and focus is not self.batch_table):
                if key == Qt.Key.Key_Space and self.preview_play_btn.isEnabled():
                    self._toggle_preview_play()
                    return True
                if key in (Qt.Key.Key_Left, Qt.Key.Key_Right) and self.audio_player.state in ("playing", "paused"):
                    if self._preview_duration > 0:
                        step = -10.0 if key == Qt.Key.Key_Left else 10.0
                        self._seek_preview_relative(step)
                        return True
        return super().eventFilter(obj, event)

    def _focus_search_box(self) -> None:
        target = {
            "gd": self.search_input,
            "local": self.local_search_input,
            "batch": self.batch_filter_input,
            "queue": self.queue_filter_input,
        }.get(self._mode)
        if target is not None:
            target.setFocus()
            target.selectAll()

    # --- Theme, Icons, Adaptive Accent ---

    def apply_theme_settings(
        self,
        *,
        theme_mode: str | None = None,
        theme_preset: str | None = None,
        adaptive_accent: bool | None = None,
        accent_color: str | None = None,
        ui_font_size: int | None = None,
        persist: bool = True,
    ) -> None:
        """Apply visual/theme changes immediately, optionally persisting to settings.json."""
        updates: dict[str, Any] = {}
        if theme_mode is not None:
            updates["theme_mode"] = theme_mode
        if theme_preset is not None:
            updates["theme_preset"] = theme_preset
        if adaptive_accent is not None:
            updates["adaptive_accent"] = adaptive_accent
        if accent_color is not None:
            updates["accent_color"] = accent_color
        if ui_font_size is not None:
            updates["ui_font_size"] = 14 if ui_font_size == 14 else 12
        if not updates:
            return
        self._adaptive_theme_timer.stop()
        if persist:
            self._save_persisted_settings(**updates)
        else:
            self.settings = replace(self.settings, **updates)
        self._apply_theme()

    def _build_preset_preview_menu(
        self,
    ) -> tuple[StyledMenu, dict[Any, tuple[str, str]], dict[Any, str], Any, Any]:
        menu = StyledMenu(self)
        active_tid = theme_id_from_settings(self.settings.theme_mode, self.settings.theme_preset)
        accent_fg = accent_fg_hex(self._palette.accent)
        check_icon = make_text_check_icon(self._palette.text, accent_fg, size=16)
        blank_icon = make_blank_icon(16)

        theme_actions: dict[Any, tuple[str, str]] = {}
        for tid, label, mode, preset in UNIFIED_THEME_OPTIONS:
            act = menu.addAction(check_icon if tid == active_tid else blank_icon, label)
            theme_actions[act] = (mode, preset)

        menu.addSeparator()
        accent_menu = menu.addMenu(blank_icon, "主題色")
        accent_actions: dict[Any, str] = {}
        preset_def = resolve_theme_palette(is_dark=self._is_dark, preset=self.settings.theme_preset).accent
        preset_hexes = {hx for hx, _ in ACCENT_COLOR_OPTIONS}
        for hex_val, lbl in ACCENT_COLOR_OPTIONS:
            dot_icon = make_menu_color_dot_icon(
                hex_val or preset_def,
                checked=(self.settings.accent_color == hex_val),
                size=16,
            )
            a_act = accent_menu.addAction(dot_icon, lbl)
            accent_actions[a_act] = hex_val
        accent_menu.addSeparator()
        is_custom_accent = bool(self.settings.accent_color) and self.settings.accent_color not in preset_hexes
        custom_icon = (
            make_menu_color_dot_icon(
                self.settings.accent_color,
                checked=True,
                size=16,
            )
            if is_custom_accent
            else make_blank_icon(16)
        )
        act_custom_accent = accent_menu.addAction(custom_icon, "自訂...")

        menu.addSeparator()
        act_more = menu.addAction(blank_icon, "外觀設定")
        return menu, theme_actions, accent_actions, act_custom_accent, act_more

    def _show_preset_preview_menu(self) -> None:
        if time.monotonic() < getattr(self, "_preset_menu_suppress_until", 0.0):
            self._preset_menu_suppress_until = 0.0
            return
        menu, theme_actions, accent_actions, act_custom_accent, act_more = self._build_preset_preview_menu()

        def _on_hide() -> None:
            pill = self.status_preset_pill
            if pill.rect().contains(pill.mapFromGlobal(QCursor.pos())):
                self._preset_menu_suppress_until = time.monotonic() + 0.30

        menu.aboutToHide.connect(_on_hide)

        menu.adjustSize()
        hint = menu.sizeHint()
        pill_rect = self.status_preset_pill.rect()
        pos = self.status_preset_pill.mapToGlobal(QPoint(pill_rect.width() - hint.width(), -hint.height() - 4))
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            x = max(avail.left() + 4, min(pos.x(), avail.right() - hint.width() - 4))
            y = max(avail.top() + 4, min(pos.y(), avail.bottom() - hint.height() - 4))
            pos = QPoint(x, y)

        chosen = menu.exec(pos)
        if chosen is None:
            return
        if chosen in theme_actions:
            m_val, p_val = theme_actions[chosen]
            self.apply_theme_settings(theme_mode=m_val, theme_preset=p_val)
        elif chosen in accent_actions:
            hx = accent_actions[chosen]
            if hx:
                self.apply_theme_settings(accent_color=hx, adaptive_accent=False)
            else:
                self.apply_theme_settings(accent_color="")
        elif chosen == act_custom_accent:
            picked = QColorDialog.getColor(QColor(self._palette.accent), self, "選擇自訂主題色")
            if picked.isValid():
                self.apply_theme_settings(accent_color=picked.name().upper(), adaptive_accent=False)
        elif chosen == act_more:
            self._open_settings(category_index=3)

    def _toggle_24bit_guard(self) -> None:
        new_val = not self.settings.effective_strict_24bit
        updates: dict[str, Any] = {"strict_24bit_only": new_val}
        switched_to_999 = False
        if new_val and self.settings.gd_audio_br != 999:
            updates["gd_audio_br"] = 999
            switched_to_999 = True
        self._save_persisted_settings(**updates)
        self.pipeline.update_settings(self.settings)
        self._sync_gd_source_and_quality_controls()
        reprobed = False
        if (
            new_val
            and self._effective_inspector_mode() == "gd"
            and self._current_bundle is not None
            and self._current_bundle.local_audio_path is None
        ):
            cur_tr = self._current_bundle.selected_track
            cur_q = cur_tr.quality
            cur_is_24 = bool(cur_q is not None and cur_q.is_24bit_lossless)
            if switched_to_999 and not self._workers.is_foreground_busy():
                self.pipeline.invalidate_bundle_cache(source=cur_tr.source, track_id=cur_tr.id)
                self._load_candidate_bundle(cur_tr)
                reprobed = True
            elif cur_q is not None and not cur_is_24:
                hires_alts = [
                    c
                    for c in self._current_bundle.probed_counterparts
                    if c.audio_url and c.quality is not None and c.quality.is_24bit_lossless
                ]
                if hires_alts:
                    from ..matcher import audio_quality_rank

                    best_hi = max(hires_alts, key=audio_quality_rank)
                    self._upgrade_current_bundle_track(best_hi, notify=False)
                else:
                    # Re-probe counterparts/cross-source in background without wiping user edits, cover, or lyrics
                    self.pipeline.invalidate_bundle_cache(source=cur_tr.source, track_id=cur_tr.id)
                    reprobed = self._start_progressive_quality_probe(
                        self._current_bundle,
                        anchor_track=cur_tr,
                    )
        elif not new_val:
            self._workers.cancel_background_probe()
            self._clear_probing_track_keys()
        if self._current_bundle is not None:
            self._refresh_quality_badge(self._current_bundle)
        self._refresh_status_pills()
        self._refresh_icons(self._palette)
        if new_val and switched_to_999:
            self.toast.show_toast("已開啟 24-bit 鎖定，並切換為 24-bit 無損")
        elif new_val and reprobed:
            self.toast.show_toast("已開啟 24-bit 鎖定，正在背景補探 24-bit 音源")
        else:
            self.toast.show_toast("已開啟 24-bit 鎖定" if new_val else "已關閉 24-bit 鎖定")

    def _refresh_status_pills(self) -> None:
        self.status_24bit_pill.setText("24-bit")
        self._set_widget_prop(
            self.status_24bit_pill,
            "active",
            "true" if self.settings.effective_strict_24bit else "false",
        )
        self.status_preset_pill.setText(theme_label_for_settings(self.settings.theme_mode, self.settings.theme_preset))
        self.status_preset_pill.setIcon(make_color_dot_icon(self._palette.accent, size=10))

    def _schedule_adaptive_theme(self) -> None:
        """Debounce rapid cover-adaptive QSS rebuilds on live desktop windows."""
        if not self.isVisible() or os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            self._apply_theme()
            return
        self._adaptive_theme_timer.start(100)

    def _apply_theme(self) -> None:
        app = QApplication.instance()
        qapp = app if isinstance(app, QApplication) else None
        self._is_dark = resolve_is_dark(self.settings.theme_mode, qapp, preset=self.settings.theme_preset)
        cover_bytes = self._current_cover.data if self._current_cover is not None else None
        self._current_accent = resolve_effective_accent(
            is_dark=self._is_dark,
            preset=self.settings.theme_preset,
            accent_color=self.settings.accent_color,
            adaptive_accent=self.settings.adaptive_accent,
            cover_bytes=cover_bytes,
        )

        pal = resolve_theme_palette(
            is_dark=self._is_dark,
            preset=self.settings.theme_preset,
            accent_hex=self._current_accent,
        )
        self._palette = pal
        font_px = 14 if self.settings.ui_font_size == 14 else 12
        static_key = (self._is_dark, self.settings.theme_preset, font_px)
        accent_key = (self._is_dark, self.settings.theme_preset, self._current_accent)
        theme_key = (self._is_dark, self.settings.theme_preset, self._current_accent, font_px)
        was_visible = self.isVisible()
        if was_visible:
            self.setUpdatesEnabled(False)
        try:
            if theme_key != self._last_theme_key:
                self._last_theme_key = theme_key
                static_changed = static_key != getattr(self, "_last_static_theme_key", None)
                if static_changed:
                    self._last_static_theme_key = static_key
                    qt_pal = build_qt_palette(pal)
                    self.setPalette(qt_pal)
                    QToolTip.setPalette(qt_pal)
                    if was_visible:
                        apply_windows_titlebar_theme(
                            self,
                            is_dark=self._is_dark,
                            caption_hex=pal.chrome,
                            text_hex=pal.text,
                            border_hex=pal.hairline,
                        )
                self._last_accent_theme_key = accent_key
                # Apply cached combined QSS strictly on MainWindow (avoiding QApplication.setStyleSheet's ~500ms global repolish)
                self.setStyleSheet(
                    compose_fast_theme_qss(
                        is_dark=self._is_dark,
                        accent_hex=self._current_accent,
                        preset=self.settings.theme_preset,
                        base_font_px=font_px,
                    )
                )

            self._two_line_delegate.set_palette_colors(
                is_dark=self._is_dark,
                muted_hex=pal.muted,
                font_px=font_px,
                accent_hex=pal.accent,
                success_hex=pal.success,
                warning_hex=pal.warning,
                error_hex=pal.error,
            )
            self._progress_delegate.set_theme_colors(
                accent_hex=pal.accent,
                is_dark=self._is_dark,
                success_hex=pal.success,
                warning_hex=pal.warning,
                error_hex=pal.error,
            )
            cap = getattr(self, "api_quota_capsule", None)
            if cap is not None:
                cap.set_theme_colors(is_dark=self._is_dark, accent_hex=pal.accent)
            qbar = getattr(self, "queue_stage_bar", None)
            if qbar is not None:
                qbar.set_theme_colors(is_dark=self._is_dark, accent_hex=pal.accent)
            for pbar in (getattr(self, "progress_bar", None), getattr(self, "status_progress_bar", None)):
                if pbar is not None and hasattr(pbar, "set_theme_colors"):
                    pbar.set_theme_colors(fill_hex=pal.accent, is_dark=self._is_dark)
            slider_track = pal.border if pal.is_dark else "#D1D5DB"
            for sld in (getattr(self, "preview_slider", None), getattr(self, "preview_volume_slider", None)):
                if sld is not None and hasattr(sld, "set_theme_colors"):
                    sld.set_theme_colors(
                        fill_hex=pal.accent,
                        track_hex=slider_track,
                        ring_hex=pal.surface2,
                        disabled_hex=pal.text_tertiary,
                    )
            lview = getattr(self, "lyrics_view", None)
            if lview is not None:
                lview.set_theme_colors(is_dark=self._is_dark, accent_hex=pal.accent)
                lview.set_font_pixel_size(font_px)
            lyr_font = self.lyrics_edit.font()
            if lyr_font.pixelSize() != font_px:
                lyr_font.setPixelSize(font_px)
                self.lyrics_edit.setFont(lyr_font)

            row_h = 56 if font_px >= 14 else 50
            for tbl in (self.candidate_table, self.batch_table, self.queue_table):
                if tbl.verticalHeader().defaultSectionSize() != row_h:
                    tbl.verticalHeader().setDefaultSectionSize(row_h)

            skel_base = pal.surface2 if pal.is_dark else pal.hover
            skel_hi = QColor(pal.border).lighter(135).name() if pal.is_dark else pal.bg
            for wrap in (self.cand_table_wrap, self.batch_table_wrap, self.queue_table_wrap):
                wrap.set_skeleton_theme(
                    bg_hex=pal.bg,
                    base_hex=skel_base,
                    highlight_hex=skel_hi,
                    hairline_hex=pal.hairline,
                )
                wrap.set_skeleton_row_height(row_h)

            prev_font_px = getattr(self, "_last_applied_font_px", None)
            if font_px != prev_font_px:
                self._last_applied_font_px = font_px
                for col_lay in self._table_col_layouts:
                    col_lay.refit(font_px=font_px)
                if hasattr(self, "_update_output_label"):
                    self._update_output_label()

            self._refresh_icons(pal)
            if hasattr(self, "_tooltip_styler") and self._tooltip_styler is not None:
                self._tooltip_styler.set_theme(pal, base_font_px=font_px)
            self._refresh_status_pills()
            self._retheme_table_foregrounds(pal)
            self.viewport_repaint_tables()
            if self._last_highlighted_line is not None:
                line = self._last_highlighted_line
                self._last_highlighted_line = None
                self._highlight_lyric_line(line)
        finally:
            if was_visible:
                self.setUpdatesEnabled(True)

    def _retheme_table_foregrounds(self, pal: ThemePalette) -> None:
        muted = QColor(pal.muted)
        for row, track in enumerate(self._candidates):
            if row >= self.candidate_table.rowCount():
                break
            if track.is_variant_penalized:
                for col in (1, 2):
                    cell = self.candidate_table.item(row, col)
                    if cell is not None:
                        cell.setForeground(muted)
            self._apply_candidate_quality_cell(row, track, pal)
        self._retheme_batch_status_colors()

    def viewport_repaint_tables(self) -> None:
        for tbl in (self.candidate_table, self.batch_table, self.queue_table):
            tbl.viewport().update()

    def _refresh_nav_icons(self, pal: ThemePalette) -> None:
        def _nav_color(active: bool) -> str:
            return pal.accent if active else pal.muted

        self.gd_mode_btn.set_icon("search", _nav_color(self._mode == "gd"), size=20)
        self.local_mode_btn.set_icon("music", _nav_color(self._mode == "local"), size=20)
        self.batch_mode_btn.set_icon("folder", _nav_color(self._mode == "batch"), size=20)
        self.queue_mode_btn.set_icon("queue", _nav_color(self._mode == "queue"), size=20)

    def _refresh_icons(self, pal: ThemePalette) -> None:
        self._refresh_nav_icons(pal)
        self.settings_btn.set_icon("settings", pal.muted, size=20)

        primary_fg = accent_fg_hex(pal.accent)
        insp_active = not self._inspector_hidden_by_user
        self.sidebar_toggle_btn.setIcon(make_icon("sidebar", pal.text if self._sidebar_expanded else pal.muted, size=20))
        self.view_toggle_btn.setIcon(make_icon("panel_right", pal.text if insp_active else pal.muted, size=18))
        self.search_btn.setIcon(make_icon("search", primary_fg, size=15))
        self.pick_local_btn.setIcon(make_icon("file_audio", primary_fg, size=16))
        self.pick_folder_btn.setIcon(make_icon("folder_plus", primary_fg, size=16))
        self.queue_new_btn.setIcon(make_icon("plus", primary_fg, size=16))
        if hasattr(self, "gd_retry_btn"):
            self.gd_retry_btn.setIcon(make_icon("refresh", pal.muted, size=16))
        if hasattr(self, "local_retry_btn"):
            self.local_retry_btn.setIcon(make_icon("refresh", pal.muted, size=16))
        self.batch_match_btn.setIcon(
            make_icon("sparkles", pal.accent if self.batch_match_btn.isEnabled() else pal.muted, size=16)
        )
        self.batch_select_all_btn.setIcon(
            make_icon("check_all", pal.accent if self.batch_select_all_btn.isChecked() else pal.muted, size=16)
        )
        self.batch_retry_failed_btn.setIcon(make_icon("refresh", pal.muted, size=16))
        self.queue_retry_failed_btn.setIcon(make_icon("refresh", pal.muted, size=16))
        self.queue_add_btn.setIcon(make_icon("plus", pal.muted, size=15))
        self.queue_start_btn.setIcon(make_icon("play", pal.muted, size=14))
        self.refetch_lyrics_btn.setIcon(make_icon("refresh", pal.muted, size=14))
        self.save_lyrics_btn.setIcon(make_icon("download", pal.muted, size=14))
        self.replace_cover_btn.setIcon(make_icon("folder_open", pal.muted, size=13))
        self.save_cover_btn.setIcon(make_icon("download", pal.muted, size=13))

        if hasattr(self, "_sync_queue_start_button"):
            self._sync_queue_start_button()
        else:
            self.queue_view_start_btn.setIcon(make_icon("download", primary_fg, size=15))
        self.queue_clear_done_btn.setIcon(make_icon("broom", pal.muted, size=16))
        self.queue_clear_all_btn.setIcon(make_icon("trash", pal.muted, size=16))
        paused_fg = self._workers.is_active_paused()
        pause_icon = make_icon("play" if paused_fg else "pause", pal.accent if paused_fg else pal.muted, size=13)
        pause_tip = "繼續下載" if paused_fg else "暫停下載"
        if hasattr(self, "footer_pause_btn"):
            self.footer_pause_btn.setIcon(pause_icon)
            self.footer_pause_btn.setToolTip(pause_tip)
        if hasattr(self, "footer_cancel_btn"):
            self.footer_cancel_btn.setIcon(make_icon("x", pal.muted, size=13))
        if hasattr(self, "status_pause_btn"):
            self.status_pause_btn.setIcon(pause_icon)
            self.status_pause_btn.setToolTip(pause_tip)
        if hasattr(self, "cancel_btn"):
            self.cancel_btn.setIcon(make_icon("x", pal.muted, size=13))

        for box in (self.gd_search_box, self.local_search_box, self.batch_search_box, self.queue_search_box):
            box.set_icon_color(pal.muted)
        self.search_history_popup.set_icon_color(pal.muted)
        for wrap in (self.cand_table_wrap, self.batch_table_wrap, self.queue_table_wrap):
            wrap.set_icon_color(pal.muted)

        self._refresh_preview_transport_icons()
        if hasattr(self, "_refresh_cover_controls"):
            self._refresh_cover_controls()
        if hasattr(self, "_refresh_now_playing_bar"):
            self._refresh_now_playing_bar()
        self._update_volume_icon()
        self._update_more_tags_icon()
        self.copy_url_btn.setIcon(make_icon("copy", pal.muted, size=14))
        self.status_update_pill.setIcon(make_icon("arrow_up_circle", pal.accent, size=14))

        self.open_output_btn.setIcon(make_icon("folder_open", pal.muted, size=16))
        self.status_24bit_pill.setIcon(
            make_icon("shield", pal.accent if self.settings.effective_strict_24bit else pal.muted, size=16)
        )
        for act, icon_name in self._tray_actions:
            act.setIcon(make_icon(icon_name, pal.text, size=14))

    @staticmethod
    def _set_widget_prop(widget: QWidget, prop: str, val: str) -> None:
        set_widget_prop(widget, prop, val)
