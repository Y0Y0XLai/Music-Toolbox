"""Dual-mode lyrics view: clean synced preview mode and raw LRC timestamp editor."""

from __future__ import annotations

import re

from PySide6.QtCore import QEvent, QModelIndex, QObject, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeyEvent, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QStyleOptionViewItem,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from .theme import lyric_highlight_colors
from .widgets import set_widget_prop

_LINE_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")
_WORD_TS_RE = re.compile(r"<\d{1,3}:\d{2}(?:\.\d{1,3})?>")
_META_TAG_RE = re.compile(r"^\[(?:ti|ar|al|by|offset|re|ve):.*\]$", re.IGNORECASE)
_ROLE_ACTIVE = int(Qt.ItemDataRole.UserRole) + 1


def parse_clean_lyric_lines(raw_lrc: str) -> list[tuple[float | None, str]]:
    """Parse LRC/Enhanced-LRC into ``(timestamp_sec_or_none, clean_display_text)`` entries."""
    lines: list[tuple[float | None, str]] = []
    for raw_line in (raw_lrc or "").splitlines():
        stripped = raw_line.strip()
        if not stripped or _META_TAG_RE.fullmatch(stripped):
            continue
        ts_sec: float | None = None
        m = _LINE_TS_RE.search(stripped)
        if m:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac = m.group(3) or "0"
            ms = int(frac.ljust(3, "0")[:3])
            ts_sec = mins * 60.0 + secs + ms / 1000.0
        clean = _LINE_TS_RE.sub("", stripped)
        clean = _WORD_TS_RE.sub("", clean).strip()
        if clean:
            lines.append((ts_sec, clean))
    return lines


class _LyricLineDelegate(QStyledItemDelegate):
    """Paints crisp rounded active-line highlight pills without QSS item-background interference."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._bg_col, self._fg_col = lyric_highlight_colors(is_dark=False, accent_hex="#007AFF")

    def set_highlight_colors(self, bg_col: QColor, fg_col: QColor) -> None:
        self._bg_col = bg_col
        self._fg_col = fg_col

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        is_active = bool(index.data(_ROLE_ACTIVE))
        if not is_active:
            super().paint(painter, option, index)
            return

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(option.rect).adjusted(1.0, 1.0, -1.0, -1.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._bg_col)
        painter.drawRoundedRect(rect, 4.0, 4.0)

        font = option.font
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(self._fg_col)
        text_rect = option.rect.adjusted(8, 4, -8, -4)
        painter.drawText(
            text_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap),
            str(index.data(Qt.ItemDataRole.DisplayRole) or ""),
        )
        painter.restore()


class DualModeLyricsView(QWidget):
    """Lyrics pane offering one-click toggle between clean synced preview and raw timestamp editing."""

    lyrics_changed = Signal(str)
    seek_requested = Signal(float)
    mode_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mode = "preview"
        self._is_dark = False
        self._accent_hex = "#2563EB"
        self._parsed_lines: list[tuple[float | None, str]] = []
        self._active_row = -1
        self._active_rows: set[int] = set()
        self._styled_active_rows: set[int] = set()
        self._preview_dirty = False
        self._syncing_editor = False
        self._user_scroll_hold = False
        self._programmatic_scroll = False
        self._scroll_resume_timer = QTimer(self)
        self._scroll_resume_timer.setSingleShot(True)
        self._scroll_resume_timer.setInterval(3000)
        self._scroll_resume_timer.timeout.connect(self._on_scroll_resume_timeout)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.card_frame = QFrame(self)
        self.card_frame.setObjectName("LyricsCard")
        self.card_frame.setProperty("focused", "false")
        card_vbox = QVBoxLayout(self.card_frame)
        card_vbox.setContentsMargins(0, 0, 0, 0)
        card_vbox.setSpacing(0)

        header_bar = QFrame(self.card_frame)
        header_bar.setObjectName("LyricsCardHeader")
        header = QHBoxLayout(header_bar)
        header.setContentsMargins(8, 6, 8, 6)
        header.setSpacing(4)
        header.addStretch(1)

        seg_wrap = QFrame(header_bar)
        seg_wrap.setObjectName("LyricsModeSegment")
        seg_row = QHBoxLayout(seg_wrap)
        seg_row.setContentsMargins(2, 2, 2, 2)
        seg_row.setSpacing(2)

        self.preview_btn = QPushButton("預覽")
        self.preview_btn.setCheckable(True)
        self.preview_btn.setChecked(True)
        self.preview_btn.setFixedHeight(22)
        self.preview_btn.setObjectName("LyricsModeBtn")
        self.preview_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.preview_btn.clicked.connect(lambda: self.set_view_mode("preview"))

        self.edit_btn = QPushButton("編輯")
        self.edit_btn.setCheckable(True)
        self.edit_btn.setFixedHeight(22)
        self.edit_btn.setObjectName("LyricsModeBtn")
        self.edit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.edit_btn.clicked.connect(lambda: self.set_view_mode("edit"))

        seg_row.addWidget(self.preview_btn)
        seg_row.addWidget(self.edit_btn)
        header.addWidget(seg_wrap)
        card_vbox.addWidget(header_bar)

        self.stack = QStackedWidget(self.card_frame)
        self.stack.setObjectName("TransparentWrap")

        self._preview_stack = QStackedWidget(self.stack)
        self._preview_stack.setObjectName("TransparentWrap")
        self.preview_empty_label = QLabel("尚無歌詞")
        self.preview_empty_label.setObjectName("LyricsEmptyLabel")
        self.preview_empty_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)

        self.preview_list = QListWidget()
        self.preview_list.setObjectName("LyricsPreviewList")
        self.preview_list.setFrameShape(QFrame.Shape.NoFrame)
        self.preview_list.setWordWrap(True)
        self.preview_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.preview_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.preview_list.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delegate = _LyricLineDelegate(self.preview_list)
        self.preview_list.setItemDelegate(self._delegate)
        self.preview_list.itemClicked.connect(self._on_preview_item_clicked)

        self._preview_stack.addWidget(self.preview_empty_label)
        self._preview_stack.addWidget(self.preview_list)
        self._preview_stack.setCurrentIndex(0)

        self.raw_editor = QPlainTextEdit()
        self.raw_editor.setObjectName("LyricsRawEditor")
        self.raw_editor.setFrameShape(QFrame.Shape.NoFrame)
        self.raw_editor.setPlaceholderText("輸入或編輯歌詞...")
        self.raw_editor.textChanged.connect(self._on_editor_text_changed)

        self.stack.addWidget(self._preview_stack)
        self.stack.addWidget(self.raw_editor)
        card_vbox.addWidget(self.stack, 1)
        layout.addWidget(self.card_frame, 1)
        self.preview_list.installEventFilter(self)
        self.preview_list.viewport().installEventFilter(self)
        self.raw_editor.installEventFilter(self)
        p_sb = self.preview_list.verticalScrollBar()
        p_sb.sliderPressed.connect(self._pause_auto_scroll)
        p_sb.sliderMoved.connect(lambda _val: self._pause_auto_scroll())
        p_sb.sliderReleased.connect(self._restart_scroll_resume_timer)
        p_sb.actionTriggered.connect(self._on_preview_scrollbar_action)

    @property
    def view_mode(self) -> str:
        return self._mode

    @property
    def is_auto_scroll_paused(self) -> bool:
        return self._user_scroll_hold

    def stop_timers(self) -> None:
        self._scroll_resume_timer.stop()
        self._user_scroll_hold = False

    def _pause_auto_scroll(self) -> None:
        if self._programmatic_scroll or self._mode != "preview":
            return
        self._user_scroll_hold = True
        self._scroll_resume_timer.start(self._scroll_resume_timer.interval())

    def _restart_scroll_resume_timer(self) -> None:
        if self._user_scroll_hold:
            self._scroll_resume_timer.start(self._scroll_resume_timer.interval())

    def _on_preview_scrollbar_action(self, _action: int) -> None:
        if not self._programmatic_scroll and self._mode == "preview":
            self._pause_auto_scroll()

    def _on_scroll_resume_timeout(self) -> None:
        if self.preview_list.verticalScrollBar().isSliderDown():
            self._scroll_resume_timer.start(self._scroll_resume_timer.interval())
            return
        self._user_scroll_hold = False
        if self._mode == "preview" and 0 <= self._active_row < self.preview_list.count():
            self._scroll_preview_to_row(self._active_row)

    def _resume_auto_scroll_now(self) -> None:
        self._scroll_resume_timer.stop()
        self._user_scroll_hold = False

    def _scroll_preview_to_row(self, row: int) -> None:
        if not (0 <= row < self.preview_list.count()):
            return
        self._programmatic_scroll = True
        try:
            self.preview_list.scrollToItem(
                self.preview_list.item(row),
                QListWidget.ScrollHint.PositionAtCenter,
            )
        finally:
            self._programmatic_scroll = False

    def set_theme_colors(self, *, is_dark: bool, accent_hex: str) -> None:
        self._is_dark = is_dark
        self._accent_hex = accent_hex
        self._apply_active_highlight(force_all=True)

    def set_font_pixel_size(self, font_px: int) -> None:
        px = 14 if font_px >= 14 else 12
        for widget in (self.preview_list, self.preview_empty_label):
            f = widget.font()
            if f.pixelSize() != px:
                f.setPixelSize(px)
                widget.setFont(f)

    def set_view_mode(self, mode: str) -> None:
        if mode not in ("preview", "edit"):
            return
        changed = mode != self._mode
        self._mode = mode
        self.preview_btn.setChecked(mode == "preview")
        self.edit_btn.setChecked(mode == "edit")
        if mode == "edit":
            self._resume_auto_scroll_now()
            ed_sb = self.raw_editor.verticalScrollBar()
            saved_scroll = ed_sb.value()
            self.stack.setCurrentIndex(1)
            ed_sb.setValue(saved_scroll)
        else:
            self._resume_auto_scroll_now()
            self.stack.setCurrentIndex(0)
            if self._preview_dirty:
                self._rebuild_preview(self.raw_editor.toPlainText())
        if changed:
            self.mode_changed.emit(mode)

    def set_lyrics(self, raw_lrc: str) -> None:
        self._resume_auto_scroll_now()
        self._syncing_editor = True
        try:
            self.raw_editor.setPlainText(raw_lrc or "")
            self.raw_editor.verticalScrollBar().setValue(0)
        finally:
            self._syncing_editor = False
        if self._mode == "preview":
            self._rebuild_preview(raw_lrc or "")
        else:
            self._preview_dirty = True

    def raw_lyrics(self) -> str:
        return self.raw_editor.toPlainText()

    def _on_editor_text_changed(self) -> None:
        if self._syncing_editor:
            return
        text = self.raw_editor.toPlainText()
        if self._mode == "preview":
            self._rebuild_preview(text)
        else:
            self._preview_dirty = True
        self.lyrics_changed.emit(text)

    def _rebuild_preview(self, raw_lrc: str) -> None:
        self._preview_dirty = False
        self._parsed_lines = parse_clean_lyric_lines(raw_lrc)
        self._active_row = -1
        self._active_rows = set()
        self._styled_active_rows = set()
        self.preview_list.clear()
        for ts, text in self._parsed_lines:
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, ts)
            item.setData(_ROLE_ACTIVE, False)
            self.preview_list.addItem(item)
        self._preview_stack.setCurrentIndex(1 if self._parsed_lines else 0)

    def _on_preview_item_clicked(self, item: QListWidgetItem) -> None:
        self._resume_auto_scroll_now()
        ts = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(ts, (int, float)):
            self.seek_requested.emit(float(ts))

    def step_preview_line(self, delta: int) -> int:
        """Move active preview lyric row up/down by `delta` (skipping duplicate bilingual timestamps) and emit seek."""
        n = len(self._parsed_lines)
        if n == 0 or delta == 0:
            return self._active_row
        cur = self._active_row
        if cur < 0:
            target = 0 if delta > 0 else n - 1
        else:
            cur_ts = self._parsed_lines[cur][0]
            step = 1 if delta > 0 else -1
            target = cur + step
            # Skip twin bilingual line sharing the exact same timestamp
            if (
                0 <= target < n
                and cur_ts is not None
                and self._parsed_lines[target][0] is not None
                and abs(self._parsed_lines[target][0] - cur_ts) <= 0.02
            ):
                target += step
            target = max(0, min(n - 1, target))

        self._resume_auto_scroll_now()
        ts_target = self._parsed_lines[target][0]
        if ts_target is not None:
            self._set_active_for_row(target, force_scroll=True)
            self.seek_requested.emit(float(ts_target))
        else:
            self._set_active_for_row(target, force_scroll=True)
        return self._active_row

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is getattr(self, "preview_list", None) or watched is getattr(self, "raw_editor", None):
            if event.type() == QEvent.Type.FocusIn:
                set_widget_prop(self.card_frame, "focused", "true")
            elif event.type() == QEvent.Type.FocusOut:
                set_widget_prop(self.card_frame, "focused", "false")
        preview_list = getattr(self, "preview_list", None)
        if (
            preview_list is not None
            and (watched is preview_list or watched is preview_list.viewport())
            and event.type() == QEvent.Type.Wheel
        ):
            self._pause_auto_scroll()
        if watched is preview_list and event.type() == QEvent.Type.KeyPress:
            assert isinstance(event, QKeyEvent)
            key = event.key()
            if key == Qt.Key.Key_Up:
                self.step_preview_line(-1)
                return True
            if key == Qt.Key.Key_Down:
                self.step_preview_line(1)
                return True
        return super().eventFilter(watched, event)

    def _set_active_for_row(self, target: int, *, force_scroll: bool = False) -> None:
        rows: set[int] = set()
        if 0 <= target < len(self._parsed_lines):
            base_ts = self._parsed_lines[target][0]
            if base_ts is not None:
                while (
                    target > 0
                    and self._parsed_lines[target - 1][0] is not None
                    and abs(self._parsed_lines[target - 1][0] - base_ts) <= 0.02
                ):
                    target -= 1
                for idx, (ts, _txt) in enumerate(self._parsed_lines):
                    if ts is not None and abs(ts - base_ts) <= 0.02:
                        rows.add(idx)
            else:
                rows.add(target)
        if target != self._active_row or rows != self._active_rows:
            self._active_row = target
            self._active_rows = rows
            self._apply_active_highlight()
            if (force_scroll or not self._user_scroll_hold) and 0 <= target < self.preview_list.count():
                self._scroll_preview_to_row(target)

    def set_playback_position(self, position_sec: float) -> int:
        """Highlight active lyric line(s) for ``position_sec`` (including bilingual pairs) and return primary row."""
        target = -1
        for idx, (ts, _txt) in enumerate(self._parsed_lines):
            if ts is not None and ts <= position_sec + 0.05:
                target = idx
        # When a bilingual pair shares the same timestamp, anchor primary row at the first line of the pair
        if target > 0 and self._parsed_lines[target][0] is not None:
            t_ts = self._parsed_lines[target][0]
            while (
                target > 0
                and self._parsed_lines[target - 1][0] is not None
                and abs(self._parsed_lines[target - 1][0] - t_ts) <= 0.02
            ):
                target -= 1
        self._set_active_for_row(target)
        return self._active_row

    def _apply_active_highlight(self, *, force_all: bool = False) -> None:
        bg_col, fg_col = lyric_highlight_colors(is_dark=self._is_dark, accent_hex=self._accent_hex)
        self._delegate.set_highlight_colors(bg_col, fg_col)
        clear_bg = QColor(0, 0, 0, 0)
        count = self.preview_list.count()
        indices = range(count) if force_all else (self._styled_active_rows | self._active_rows)
        for idx in indices:
            if not (0 <= idx < count):
                continue
            item = self.preview_list.item(idx)
            if item is None:
                continue
            font = item.font()
            if idx in self._active_rows:
                font.setBold(True)
                item.setFont(font)
                item.setData(_ROLE_ACTIVE, True)
                item.setBackground(bg_col)
                item.setForeground(fg_col)
            else:
                font.setBold(False)
                item.setFont(font)
                item.setData(_ROLE_ACTIVE, False)
                item.setBackground(clear_bg)
                item.setData(Qt.ItemDataRole.ForegroundRole, None)
        self._styled_active_rows = set(self._active_rows)
        self.preview_list.viewport().update()
