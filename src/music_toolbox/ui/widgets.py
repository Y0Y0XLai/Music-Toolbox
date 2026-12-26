"""Custom Qt widgets: ToggleSwitch, ToastManager, Delegates, and DropOverlay."""

from __future__ import annotations

import math
import os
import re
from typing import Any, Callable

from PySide6.QtCore import QEvent, QItemSelectionModel, QModelIndex, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
    QValidator,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionComboBox,
    QStyleOptionViewItem,
    QTableWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .icons import make_color_dot_icon, make_icon, make_pixmap
from .theme import ACCENT_COLOR_OPTIONS, ThemePalette, build_tooltip_qss
from .win_chrome import apply_windows_titlebar_theme


def _can_animate_ui() -> bool:
    return os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"


def set_widget_prop(widget: QWidget, prop: str, val: Any) -> None:
    """Update a dynamic Qt style property and repolish only when its value actually changes."""
    if widget.property(prop) == val:
        return
    widget.setProperty(prop, val)
    widget.style().unpolish(widget)
    widget.style().polish(widget)

ROLE_PRIMARY = int(Qt.ItemDataRole.UserRole) + 10
ROLE_SUBTITLE = int(Qt.ItemDataRole.UserRole) + 11
ROLE_DIMMED = int(Qt.ItemDataRole.UserRole) + 12
ROLE_ICON_NAME = int(Qt.ItemDataRole.UserRole) + 13
ROLE_ICON_COLOR = int(Qt.ItemDataRole.UserRole) + 14
ROLE_PRIMARY_COLOR = int(Qt.ItemDataRole.UserRole) + 15
ROLE_BADGE_TEXT = int(Qt.ItemDataRole.UserRole) + 16
ROLE_BADGE_COLOR = int(Qt.ItemDataRole.UserRole) + 17

ROLE_PROGRESS = int(Qt.ItemDataRole.UserRole) + 20
ROLE_TASK_STATE = int(Qt.ItemDataRole.UserRole) + 21


class SidebarBrandButton(QPushButton):
    """Top-left app logo button: static emblem when expanded, circular expand trigger with hover affordance when collapsed."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SidebarBrandBtn")
        self.setProperty("collapsed", "false")
        self.setFixedSize(36, 36)
        self.setIconSize(QSize(24, 24))
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._collapsed = False
        self._hovered = False
        self._logo_pixmap = QPixmap()
        self._hover_color = "#FFFFFF"

    def set_logo_pixmap(self, pm: QPixmap) -> None:
        self._logo_pixmap = pm
        self._sync_visual()

    def pixmap(self) -> QPixmap:
        return self._logo_pixmap

    def set_hover_icon_color(self, color_hex: str) -> None:
        self._hover_color = color_hex
        self._sync_visual()

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        if not self._collapsed:
            self._hovered = False
        set_widget_prop(self, "collapsed", "true" if self._collapsed else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor if self._collapsed else Qt.CursorShape.ArrowCursor)
        self.setToolTip("展開側欄 · Ctrl+B" if self._collapsed else "")
        self.setAccessibleName("展開導覽側欄" if self._collapsed else "Music Toolbox")
        self._sync_visual()

    def _sync_visual(self) -> None:
        if self._collapsed and self._hovered:
            self.setIconSize(QSize(20, 20))
            self.setIcon(make_icon("sidebar", self._hover_color, size=20))
        else:
            self.setIconSize(QSize(24, 24))
            self.setIcon(QIcon(self._logo_pixmap) if not self._logo_pixmap.isNull() else QIcon())

    def enterEvent(self, event: Any) -> None:
        super().enterEvent(event)
        if self._collapsed:
            self._hovered = True
            self._sync_visual()

    def leaveEvent(self, event: Any) -> None:
        super().leaveEvent(event)
        if self._hovered:
            self._hovered = False
            self._sync_visual()


class NavSidebarButton(QPushButton):
    """Collapsible left-rail navigation button keeping icons fixed at identical (x, y) across expanded and icon-only states."""

    def __init__(
        self,
        title: str,
        icon_name: str,
        *,
        icon_color: str = "#71717A",
        checkable: bool = True,
        tooltip: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("NavBtn")
        self.setProperty("collapsed", "false")
        self.setCheckable(checkable)
        self.setFixedHeight(40)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        if tooltip:
            self.setToolTip(tooltip)

        self._collapsed = False
        self._badge_count = 0
        self._icon_name = icon_name

        self._row = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._row.setContentsMargins(11, 0, 11, 0)
        self._row.setSpacing(12)
        self._row.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(24, 24)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("NavTitle")
        self.title_label.setMinimumWidth(0)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self.badge_label = QLabel("")
        self.badge_label.setObjectName("NavBadge")
        self.badge_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.badge_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.badge_label.hide()

        self._row.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self._row.addWidget(self.title_label, 1)
        self._row.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.toggled.connect(self.set_active)
        self.set_active(False)
        self.set_icon(icon_name, icon_color)

    def set_active(self, active: bool) -> None:
        set_widget_prop(self.title_label, "active", "true" if active else "false")

    def set_icon(self, icon_name: str, color_hex: str, size: int = 20) -> None:
        self._icon_name = icon_name
        self.icon_label.setPixmap(make_pixmap(icon_name, color_hex, size=size))

    def set_badge_count(self, count: int) -> None:
        self._badge_count = max(0, int(count))
        self.badge_label.setText(str(self._badge_count) if self._badge_count > 0 else "")
        self.badge_label.setVisible((not self._collapsed) and self._badge_count > 0)

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        set_widget_prop(self, "collapsed", "true" if self._collapsed else "false")
        self.title_label.setVisible(not self._collapsed)
        self.badge_label.setVisible((not self._collapsed) and self._badge_count > 0)


class FilterPillBar(QFrame):
    """Lightweight horizontal inline filter pill bar placed directly above a view's table."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("FilterPillBar")
        self.setFixedHeight(40)

        self._outer = QHBoxLayout(self)
        self._outer.setContentsMargins(8, 4, 8, 4)
        self._outer.setSpacing(6)

        self._pills_layout = QHBoxLayout()
        self._pills_layout.setContentsMargins(0, 0, 0, 0)
        self._pills_layout.setSpacing(2)
        self._outer.addLayout(self._pills_layout)
        self._outer.addStretch(1)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        self._pill_order: list[str] = []
        self._on_select: Callable[[str], None] | None = None
        self._right_widget: QWidget | None = None

    def set_right_widget(self, widget: QWidget | None) -> None:
        if self._right_widget is not None:
            self._outer.removeWidget(self._right_widget)
            self._right_widget = None
        if widget is not None:
            self._outer.addWidget(widget)
            self._right_widget = widget

    def set_pills(
        self,
        specs: list[tuple[str, str, int]],
        active_key: str,
        on_select: Callable[[str], None],
    ) -> None:
        self._on_select = on_select
        new_keys = [k for k, _, _ in specs]
        if new_keys == self._pill_order:
            for key, title, count in specs:
                btn = self._buttons[key]
                btn.setText(f"{title} ({count})" if (count > 0 or key == "all") else title)
                btn.setChecked(key == active_key)
            return

        for btn in list(self._group.buttons()):
            self._group.removeButton(btn)
        while self._pills_layout.count():
            item = self._pills_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        self._buttons.clear()
        self._pill_order = new_keys

        for key, title, count in specs:
            label = f"{title} ({count})" if (count > 0 or key == "all") else title
            btn = QPushButton(label)
            btn.setObjectName("FilterPill")
            btn.setCheckable(True)
            btn.setChecked(key == active_key)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=key: self._handle_click(k))
            self._group.addButton(btn)
            self._pills_layout.addWidget(btn)
            self._buttons[key] = btn

    def _handle_click(self, key: str) -> None:
        if self._on_select is not None:
            self._on_select(key)


class SearchSkeletonWidget(QWidget):
    """Animated shimmering skeleton placeholder mimicking the two-line candidate table while searching."""

    _TITLE_RATIOS = (0.56, 0.42, 0.64, 0.48, 0.60, 0.38, 0.54, 0.46, 0.58, 0.44)
    _SUB_RATIOS = (0.38, 0.30, 0.44, 0.34, 0.40, 0.28, 0.36, 0.32, 0.42, 0.30)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SearchSkeletonPane")
        self._bg = QColor("#FFFFFF")
        self._base = QColor("#EAEAEF")
        self._highlight = QColor("#F7F7FA")
        self._hairline = QColor("#E8E8EE")
        self._row_height = 50
        self._phase = -0.35
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._tick)

    def set_theme_colors(
        self,
        *,
        bg_hex: str,
        base_hex: str,
        highlight_hex: str,
        hairline_hex: str,
    ) -> None:
        self._bg = QColor(bg_hex)
        self._base = QColor(base_hex)
        self._highlight = QColor(highlight_hex)
        self._hairline = QColor(hairline_hex)
        self.update()

    def set_row_height(self, row_h: int) -> None:
        self._row_height = max(44, int(row_h))
        self.update()

    def _tick(self) -> None:
        self._phase += 0.032
        if self._phase > 1.35:
            self._phase = -0.35
        self.update()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if _can_animate_ui() and not self._timer.isActive():
            self._phase = -0.35
            self._timer.start()

    def hideEvent(self, event: Any) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        _ = event
        w = float(self.width())
        h = float(self.height())
        if w <= 0 or h <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), self._bg)

        band = max(140.0, w * 0.36)
        center = self._phase * w
        grad = QLinearGradient(center - band, 0.0, center + band, 0.0)
        grad.setColorAt(0.0, self._base)
        grad.setColorAt(0.5, self._highlight)
        grad.setColorAt(1.0, self._base)

        header_h = 33.0
        p.setPen(QPen(self._hairline, 1.0))
        p.drawLine(0, int(header_h), int(w), int(header_h))

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(grad)
        p.drawRoundedRect(QRectF(12.0, 11.0, 40.0, 10.0), 4.0, 4.0)
        ver_col_w = 96.0
        src_col_w = 72.0
        if w >= 320.0:
            p.drawRoundedRect(QRectF(w - ver_col_w - src_col_w, 11.0, 32.0, 10.0), 4.0, 4.0)
            p.drawRoundedRect(QRectF(w - ver_col_w, 11.0, 32.0, 10.0), 4.0, 4.0)

        row_h = float(self._row_height)
        y = header_h + 1.0
        row_idx = 0
        right_reserved = (ver_col_w + src_col_w + 16.0) if w >= 320.0 else 24.0
        text_left = 12.0 + 32.0 + 12.0
        max_text_w = max(80.0, w - text_left - right_reserved)

        while y < h and row_idx < 16:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(grad)
            tile_y = y + (row_h - 32.0) / 2.0
            p.drawRoundedRect(QRectF(12.0, tile_y, 32.0, 32.0), 8.0, 8.0)

            tr = self._TITLE_RATIOS[row_idx % len(self._TITLE_RATIOS)]
            sr = self._SUB_RATIOS[row_idx % len(self._SUB_RATIOS)]
            title_y = y + (row_h - 28.0) / 2.0
            p.drawRoundedRect(QRectF(text_left, title_y, max(64.0, max_text_w * tr), 12.0), 4.0, 4.0)
            p.drawRoundedRect(QRectF(text_left, title_y + 18.0, max(48.0, max_text_w * sr), 10.0), 4.0, 4.0)

            if w >= 320.0:
                pill_y = y + (row_h - 12.0) / 2.0
                p.drawRoundedRect(QRectF(w - ver_col_w - src_col_w, pill_y, 44.0, 12.0), 4.0, 4.0)
                p.drawRoundedRect(QRectF(w - ver_col_w, pill_y, 68.0, 12.0), 4.0, 4.0)

            p.setPen(QPen(self._hairline, 1.0))
            p.drawLine(0, int(y + row_h - 1.0), int(w), int(y + row_h - 1.0))
            y += row_h
            row_idx += 1

        p.end()


class TableWithEmptyState(QWidget):
    """Wraps a table widget with a clean centered empty-state guide and optional loading skeleton."""

    def __init__(self, table: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.table = table
        self._icon_name = "music"
        self._cta_cb: Callable[[], None] | None = None
        self._is_empty = True
        self._is_loading = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.stack = QStackedWidget()
        root.addWidget(self.stack)

        self.empty_pane = QFrame()
        self.empty_pane.setObjectName("EmptyStatePane")
        outer = QHBoxLayout(self.empty_pane)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)

        inner = QWidget()
        inner.setObjectName("ToolbarPage")
        inner.setMaximumWidth(400)
        vbox = QVBoxLayout(inner)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(8)
        vbox.addStretch(1)

        self.icon_label = QLabel()
        self.icon_label.setFixedSize(40, 40)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        vbox.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self.title_label = QLabel("")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setStyleSheet("font-size: 16px; font-weight: 600;")
        vbox.addWidget(self.title_label)

        self.subtitle_label = QLabel("")
        self.subtitle_label.setObjectName("MutedLabel")
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        vbox.addWidget(self.subtitle_label)

        self.cta_btn = QPushButton("")
        self.cta_btn.setObjectName("PrimaryButton")
        self.cta_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cta_btn.clicked.connect(self._on_cta_clicked)
        self.cta_btn.hide()
        vbox.addSpacing(4)
        vbox.addWidget(self.cta_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        vbox.addStretch(1)
        outer.addWidget(inner, 8)
        outer.addStretch(1)
        self.loading_pane = SearchSkeletonWidget()
        self.stack.addWidget(self.empty_pane)
        self.stack.addWidget(table)
        self.stack.addWidget(self.loading_pane)

    def _on_cta_clicked(self) -> None:
        if self._cta_cb is not None:
            self._cta_cb()

    def set_content(
        self,
        title: str,
        subtitle: str,
        icon_name: str,
        *,
        cta_text: str = "",
        on_cta: Callable[[], None] | None = None,
    ) -> None:
        self._icon_name = icon_name
        self.title_label.setText(title)
        self.subtitle_label.setText(subtitle)
        self.subtitle_label.setVisible(bool(subtitle))
        self._cta_cb = on_cta
        if cta_text and on_cta is not None:
            self.cta_btn.setText(cta_text)
            self.cta_btn.show()
        else:
            self.cta_btn.hide()

    def set_icon_color(self, color_hex: str) -> None:
        self.icon_label.setPixmap(make_pixmap(self._icon_name, color_hex, size=32))

    def set_skeleton_theme(
        self,
        *,
        bg_hex: str,
        base_hex: str,
        highlight_hex: str,
        hairline_hex: str,
    ) -> None:
        self.loading_pane.set_theme_colors(
            bg_hex=bg_hex,
            base_hex=base_hex,
            highlight_hex=highlight_hex,
            hairline_hex=hairline_hex,
        )

    def set_skeleton_row_height(self, row_h: int) -> None:
        self.loading_pane.set_row_height(row_h)

    def set_empty(self, is_empty: bool) -> None:
        self._is_empty = bool(is_empty)
        if not self._is_loading:
            self.stack.setCurrentIndex(0 if self._is_empty else 1)

    def set_loading(self, loading: bool) -> None:
        self._is_loading = bool(loading)
        if self._is_loading:
            self.stack.setCurrentIndex(2)
        else:
            self.stack.setCurrentIndex(0 if self._is_empty else 1)


class AutoFitTableColumns(QObject):
    """Keeps metadata columns single-line/unclipped, lets main column resize freely, and snaps right edge flush to viewport."""

    def __init__(
        self,
        table: QTableWidget,
        *,
        stretch_col: int,
        fit_cols: dict[int, tuple[str, ...]],
        fixed_cols: dict[int, int] | None = None,
        min_stretch_w: int = 200,
        max_fit_w: int = 220,
        max_fit_widths: dict[int, int] | None = None,
        extra_pad: int = 34,
        collapsible_cols: tuple[tuple[int, int], ...] = (),
    ) -> None:
        super().__init__(table)
        self._table = table
        self._stretch_col = stretch_col
        self._fit_cols = dict(fit_cols)
        self._fixed_cols = dict(fixed_cols or {})
        self._min_stretch_w = min_stretch_w
        self._max_fit_w = max_fit_w
        self._max_fit_widths = dict(max_fit_widths or {})
        self._extra_pad = extra_pad
        self._collapsible_cols = tuple(collapsible_cols)
        self._font_px = 12
        self._min_widths: dict[int, int] = {}
        self._user_widened_stretch = False
        self._internal_resize = False

        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        for col in range(table.columnCount()):
            if col in self._fixed_cols:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Fixed)
                table.setColumnWidth(col, self._fixed_cols[col])
            else:
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        header.sectionResized.connect(self._on_section_resized)
        table.viewport().installEventFilter(self)
        self.refit(font_px=self._font_px, reset_stretch=True)

    def min_width_for(self, col: int) -> int:
        if col == self._stretch_col:
            return self._min_stretch_w
        if col in self._fixed_cols:
            return self._fixed_cols[col]
        return self._min_widths.get(col, 56)

    def _compute_col_min_width(self, col: int) -> int:
        tbl = self._table
        cell_font = QFont(tbl.font())
        cell_font.setPixelSize(max(self._font_px, cell_font.pixelSize() if cell_font.pixelSize() > 0 else 0))
        hdr_font = QFont(cell_font)
        hdr_font.setWeight(QFont.Weight.DemiBold)
        fm_cell = QFontMetrics(cell_font)
        fm_hdr = QFontMetrics(hdr_font)

        hdr_item = tbl.horizontalHeaderItem(col)
        max_w = fm_hdr.horizontalAdvance(hdr_item.text()) if hdr_item is not None else 0
        for sample in self._fit_cols.get(col, ()):
            max_w = max(max_w, fm_cell.horizontalAdvance(sample))
        for row in range(tbl.rowCount()):
            it = tbl.item(row, col)
            if it is None:
                continue
            txt = it.text()
            if txt:
                max_w = max(max_w, fm_cell.horizontalAdvance(txt))
            primary = it.data(ROLE_PRIMARY)
            if primary:
                max_w = max(max_w, fm_hdr.horizontalAdvance(str(primary)))
        cap = self._max_fit_widths.get(col, self._max_fit_w)
        return min(cap, max(56, max_w + self._extra_pad))

    def _visible_cols(self) -> list[int]:
        return [c for c in range(self._table.columnCount()) if not self._table.isColumnHidden(c)]

    def _flexible_right_cols(self, after_col: int) -> list[int]:
        return [
            c
            for c in range(after_col + 1, self._table.columnCount())
            if c not in self._fixed_cols and not self._table.isColumnHidden(c)
        ]

    def _snap_right_edge(self, *, changed_col: int | None = None) -> None:
        vp_w = self._table.viewport().width()
        if vp_w <= 0:
            return
        vis_cols = self._visible_cols()
        if not vis_cols:
            return
        total_w = sum(self._table.columnWidth(c) for c in vis_cols)
        if total_w == vp_w:
            return

        if total_w < vp_w:
            gap = vp_w - total_w
            if changed_col is not None:
                right_flex = self._flexible_right_cols(changed_col)
                absorb_col = right_flex[0] if right_flex else (
                    self._stretch_col if changed_col != self._stretch_col else changed_col
                )
            else:
                absorb_col = self._stretch_col
            self._table.setColumnWidth(absorb_col, self._table.columnWidth(absorb_col) + gap)
            return

        # total_w > vp_w: reclaim slack above minimums so right edge stays snapped flush unless user intentionally widened stretch_col past viewport
        overflow = total_w - vp_w
        if changed_col == self._stretch_col:
            candidates = self._flexible_right_cols(self._stretch_col)
        elif changed_col is not None:
            candidates = self._flexible_right_cols(changed_col)
            if self._stretch_col != changed_col and self._stretch_col not in candidates:
                candidates.append(self._stretch_col)
        else:
            candidates = [self._stretch_col] + [
                c for c in vis_cols if c != self._stretch_col and c not in self._fixed_cols
            ]

        for col in candidates:
            if overflow <= 0:
                break
            cur_w = self._table.columnWidth(col)
            floor_w = self.min_width_for(col)
            slack = max(0, cur_w - floor_w)
            if slack > 0:
                take = min(overflow, slack)
                self._table.setColumnWidth(col, cur_w - take)
                overflow -= take

    def _sync_collapsible_cols(self) -> bool:
        if not self._collapsible_cols:
            return False
        vp_w = self._table.viewport().width()
        if vp_w <= 0:
            return False
        changed = False
        for col, min_vp_w in self._collapsible_cols:
            if not (0 <= col < self._table.columnCount()):
                continue
            should_hide = vp_w < min_vp_w
            if self._table.isColumnHidden(col) != should_hide:
                self._table.setColumnHidden(col, should_hide)
                changed = True
        return changed

    def refit(self, *, font_px: int | None = None, reset_stretch: bool = False) -> None:
        if font_px is not None:
            self._font_px = 14 if font_px >= 14 else 12
        if reset_stretch:
            self._user_widened_stretch = False
        self._internal_resize = True
        try:
            self._sync_collapsible_cols()
            for col, fixed_w in self._fixed_cols.items():
                if not self._table.isColumnHidden(col):
                    self._table.setColumnWidth(col, fixed_w)
            for col in self._fit_cols:
                if self._table.isColumnHidden(col):
                    continue
                req = self._compute_col_min_width(col)
                self._min_widths[col] = req
                if self._table.columnWidth(col) < req or reset_stretch:
                    self._table.setColumnWidth(col, req)
            self._snap_right_edge(changed_col=None)
        finally:
            self._internal_resize = False

    def _on_section_resized(self, col: int, _old_size: int, new_size: int) -> None:
        if self._internal_resize or self._table.isColumnHidden(col):
            return
        self._internal_resize = True
        try:
            floor_w = self.min_width_for(col)
            if new_size < floor_w:
                self._table.setColumnWidth(col, floor_w)
            self._snap_right_edge(changed_col=col)
            vp_w = self._table.viewport().width()
            total_w = sum(self._table.columnWidth(c) for c in self._visible_cols())
            if col == self._stretch_col:
                self._user_widened_stretch = vp_w > 0 and total_w > vp_w
        finally:
            self._internal_resize = False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize:
            try:
                if watched is self._table.viewport() and not self._internal_resize:
                    self._internal_resize = True
                    try:
                        cols_toggled = self._sync_collapsible_cols()
                        if cols_toggled:
                            for col in self._fit_cols:
                                if not self._table.isColumnHidden(col):
                                    req = self._compute_col_min_width(col)
                                    self._min_widths[col] = req
                                    if self._table.columnWidth(col) < req:
                                        self._table.setColumnWidth(col, req)
                        vp_w = self._table.viewport().width()
                        total_w = sum(self._table.columnWidth(c) for c in self._visible_cols())
                        if cols_toggled or not self._user_widened_stretch or total_w < vp_w:
                            self._snap_right_edge(changed_col=None)
                            if total_w <= vp_w:
                                self._user_widened_stretch = False
                    finally:
                        self._internal_resize = False
            except RuntimeError:
                return False
        return super().eventFilter(watched, event)


class SearchBox(QFrame):
    """Top search or filter bar with left icon and auto-hiding shortcut chip."""

    def __init__(
        self,
        placeholder: str,
        *,
        shortcut_hint: str = "Ctrl+F",
        accessible_name: str = "搜尋框",
        filter_mode: bool = False,
        min_width: int = 220,
        max_width: int = 440,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._filter_mode = bool(filter_mode)
        self.setObjectName("ToolbarSearchBox")
        self.setProperty("focused", "false")
        self.setFixedHeight(32)
        self.setMinimumWidth(min_width)
        self.setMaximumWidth(max_width)

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 0, 8, 0)
        row.setSpacing(8)

        self.icon_btn = QPushButton(self)
        self.icon_btn.setObjectName("SearchBoxIconBtn")
        self.icon_btn.setFixedSize(20, 20)
        if self._filter_mode:
            self.icon_btn.setCursor(Qt.CursorShape.ArrowCursor)
            self.icon_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.icon_btn.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self.icon_btn.setAccessibleName("")
        else:
            self.icon_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self.icon_btn.setAccessibleName("執行搜尋")

        self.edit = QLineEdit(self)
        self.edit.setObjectName("SearchBoxInput")
        self.edit.setPlaceholderText(placeholder)
        self.edit.setAccessibleName(accessible_name)
        self.edit.setClearButtonEnabled(True)
        self.edit.textChanged.connect(self._sync_keycap)
        self.edit.installEventFilter(self)

        self.keycap = QLabel(shortcut_hint, self)
        self.keycap.setObjectName("KeycapHint")
        self.keycap.setFixedHeight(20)
        self.keycap.setAlignment(Qt.AlignmentFlag.AlignCenter)

        row.addWidget(self.icon_btn)
        row.addWidget(self.edit, 1)
        row.addWidget(self.keycap)
        self.keycap.setVisible(bool(shortcut_hint))

    def set_icon_color(self, color_hex: str) -> None:
        self.icon_btn.setIcon(make_icon("search", color_hex, size=16))

    def _sync_keycap(self, text: str) -> None:
        self.keycap.setVisible(not bool(text) and bool(self.keycap.text()))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.edit:
            if event.type() == QEvent.Type.FocusIn:
                set_widget_prop(self, "focused", "true")
            elif event.type() == QEvent.Type.FocusOut:
                set_widget_prop(self, "focused", "false")
        return super().eventFilter(watched, event)


class RoundedProgressBar(QProgressBar):
    """Clipped QPainter pill progress bar whose track and indeterminate/determinate fill never clip square edges."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setTextVisible(False)
        self._fill_color = QColor("#007AFF")
        self._track_color = QColor(148, 163, 184, 56)
        self._phase = 0.0
        self._indet_timer = QTimer(self)
        self._indet_timer.setInterval(24)
        self._indet_timer.timeout.connect(self._tick_indeterminate)

    def set_theme_colors(self, *, fill_hex: str, is_dark: bool, track_color: QColor | None = None) -> None:
        self._fill_color = QColor(fill_hex)
        if track_color is not None:
            self._track_color = QColor(track_color)
        else:
            self._track_color = QColor(148, 163, 184, 56) if is_dark else QColor(15, 23, 42, 32)
        self.update()

    def _is_indeterminate(self) -> bool:
        return self.minimum() == 0 and self.maximum() == 0

    def _sync_timer(self) -> None:
        if self._is_indeterminate() and self.isVisible() and _can_animate_ui():
            if not self._indet_timer.isActive():
                self._indet_timer.start()
        else:
            if self._indet_timer.isActive():
                self._indet_timer.stop()

    def stop_animation(self) -> None:
        if self._indet_timer.isActive():
            self._indet_timer.stop()

    def _tick_indeterminate(self) -> None:
        self._phase = (self._phase + 0.025) % 2.0
        self.update()

    def setRange(self, minimum: int, maximum: int) -> None:
        super().setRange(minimum, maximum)
        self._sync_timer()
        self.update()

    def setMinimum(self, minimum: int) -> None:
        super().setMinimum(minimum)
        self._sync_timer()
        self.update()

    def setMaximum(self, maximum: int) -> None:
        super().setMaximum(maximum)
        self._sync_timer()
        self.update()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event: Any) -> None:
        self.stop_animation()
        super().hideEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        _ = event
        w = float(self.width())
        h = float(self.height())
        if w <= 0.0 or h <= 0.0:
            return

        r = h / 2.0
        track_rect = QRectF(0.0, 0.0, w, h)
        track_path = QPainterPath()
        track_path.addRoundedRect(track_rect, r, r)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)

        p.setBrush(self._track_color)
        p.drawPath(track_path)

        p.setClipPath(track_path)
        p.setBrush(self._fill_color)
        if self._is_indeterminate():
            seg_w = max(h * 2.2, w * 0.34)
            # Smooth sine ping-pong strictly inside [0, w - seg_w] so both ends stay full semicircles
            t = 0.5 - 0.5 * math.cos(self._phase * math.pi)
            x0 = t * max(0.0, w - seg_w)
            p.drawRoundedRect(QRectF(x0, 0.0, min(seg_w, w), h), r, r)
        else:
            span = max(1, self.maximum() - self.minimum())
            ratio = max(0.0, min(1.0, (self.value() - self.minimum()) / float(span)))
            if ratio > 0.0:
                fill_w = max(h if ratio > 0.0 else 0.0, w * ratio)
                fill_w = min(w, fill_w)
                p.drawRoundedRect(QRectF(0.0, 0.0, fill_w, h), r, r)
        p.end()


class RoundedSlider(QSlider):
    """Anti-aliased QPainter horizontal slider with true pill-rounded groove/fill, hover knob, and click-to-seek."""

    def __init__(
        self,
        orientation: Qt.Orientation = Qt.Orientation.Horizontal,
        parent: QWidget | None = None,
        *,
        ignore_wheel: bool = True,
    ) -> None:
        super().__init__(orientation, parent)
        self._ignore_wheel = bool(ignore_wheel)
        self._fill_color = QColor("#007AFF")
        self._track_color = QColor("#4C566A")
        self._ring_color = QColor("#2E3440")
        self._disabled_fill = QColor("#6E6E73")
        self._hovered = False
        self._dragging = False
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(20)

    def set_theme_colors(
        self,
        *,
        fill_hex: str,
        track_hex: str,
        ring_hex: str,
        disabled_hex: str = "#6E6E73",
    ) -> None:
        self._fill_color = QColor(fill_hex)
        self._track_color = QColor(track_hex)
        self._ring_color = QColor(ring_hex)
        self._disabled_fill = QColor(disabled_hex)
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._ignore_wheel:
            event.ignore()
            return
        super().wheelEvent(event)

    def enterEvent(self, event: Any) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def _value_for_x(self, x_pos: float) -> int:
        pad = 7.0
        usable = max(1.0, float(self.width()) - 2.0 * pad)
        ratio = max(0.0, min(1.0, (x_pos - pad) / usable))
        return int(round(self.minimum() + ratio * (self.maximum() - self.minimum())))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._dragging = True
            self.setSliderDown(True)
            self.sliderPressed.emit()
            val = self._value_for_x(float(event.position().x()))
            if val != self.value():
                self.setValue(val)
            self.sliderMoved.emit(val)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging and self.isEnabled():
            val = self._value_for_x(float(event.position().x()))
            if val != self.value():
                self.setValue(val)
            self.sliderMoved.emit(val)
            self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            self.setSliderDown(False)
            val = self._value_for_x(float(event.position().x()))
            if val != self.value():
                self.setValue(val)
            self.sliderReleased.emit()
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        _ = event
        w = float(self.width())
        h = float(self.height())
        if w <= 14.0 or h <= 0.0:
            return

        pad = 7.0
        groove_h = 4.0
        groove_r = groove_h / 2.0
        groove_y = (h - groove_h) / 2.0
        groove_w = max(4.0, w - 2.0 * pad)
        groove_rect = QRectF(pad, groove_y, groove_w, groove_h)

        span = max(1, self.maximum() - self.minimum())
        ratio = max(0.0, min(1.0, (self.value() - self.minimum()) / float(span)))
        knob_cx = pad + groove_w * ratio
        knob_cy = h / 2.0

        fill_col = self._fill_color if self.isEnabled() else self._disabled_fill
        track_col = QColor(self._track_color)
        if not self.isEnabled():
            track_col.setAlpha(110)

        groove_path = QPainterPath()
        groove_path.addRoundedRect(groove_rect, groove_r, groove_r)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)

        p.setBrush(track_col)
        p.drawPath(groove_path)

        if ratio > 0.0:
            p.save()
            p.setClipPath(groove_path)
            p.setBrush(fill_col)
            fill_w = max(groove_h, knob_cx - pad + groove_r)
            p.drawRoundedRect(QRectF(pad, groove_y, min(groove_w, fill_w), groove_h), groove_r, groove_r)
            p.restore()

        if self.isEnabled() or ratio > 0.0:
            knob_r = 6.5 if (self._hovered or self._dragging) and self.isEnabled() else 5.5
            p.setPen(QPen(self._ring_color, 1.5))
            p.setBrush(fill_col)
            p.drawEllipse(QRectF(knob_cx - knob_r, knob_cy - knob_r, knob_r * 2.0, knob_r * 2.0))
        p.end()


class ToggleSwitch(QAbstractButton):
    """Apple-proportioned pill toggle switch with QCheckBox-compatible API."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(40, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._accent_color = QColor("#007AFF")
        self._off_track = QColor("#D1D5DB")
        self._is_dark = False

    def set_theme_colors(self, *, accent_hex: str, is_dark: bool) -> None:
        self._accent_color = QColor(accent_hex)
        self._is_dark = is_dark
        self._off_track = QColor("#424246") if is_dark else QColor("#D8D8DF")
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(40, 24)

    def paintEvent(self, event: QPaintEvent) -> None:
        _ = event
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        checked = self.isChecked()
        enabled = self.isEnabled()

        track_color = QColor(self._accent_color if checked else self._off_track)
        if not enabled:
            track_color.setAlpha(110)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(track_color)
        p.drawRoundedRect(QRectF(0.0, 0.0, float(self.width()), float(self.height())), 12.0, 12.0)

        knob_d = 16.0
        knob_x = (self.width() - knob_d - 4.0) if checked else 4.0
        knob_y = (self.height() - knob_d) / 2.0
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(knob_x, knob_y, knob_d, knob_d))
        p.end()


class ToastManager(QObject):
    """Non-intrusive floating bottom-right toast banner anchored inside a QWidget window."""

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self._host = host
        self._banner = QFrame(host)
        self._banner.setObjectName("ToastBanner")
        self._banner.setProperty("toastLevel", "info")
        self._banner.setVisible(False)
        self._banner.setCursor(Qt.CursorShape.PointingHandCursor)
        self._banner.installEventFilter(self)

        row = QHBoxLayout(self._banner)
        row.setContentsMargins(10, 8, 14, 8)
        row.setSpacing(10)
        self._accent_bar = QFrame()
        self._accent_bar.setObjectName("ToastAccentBar")
        self._accent_bar.setFixedSize(3, 16)
        self._accent_bar.setProperty("toastLevel", "info")
        self._label = QLabel("")
        self._label.setWordWrap(True)
        self._label.setMaximumWidth(320)
        row.addWidget(self._accent_bar)
        row.addWidget(self._label)

        self._on_click: Callable[[], None] | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._hide_toast)

        host.installEventFilter(self)

    def _hide_toast(self) -> None:
        self._on_click = None
        self._banner.hide()

    def show_toast(
        self,
        message: str,
        *,
        level: str = "info",
        duration_ms: int = 3200,
        on_click: Callable[[], None] | None = None,
    ) -> None:
        self._timer.stop()
        self._on_click = on_click
        set_widget_prop(self._banner, "toastLevel", level)
        set_widget_prop(self._accent_bar, "toastLevel", level)
        self._label.setText(message)
        text_w = self._label.fontMetrics().horizontalAdvance(message)
        max_w = max(220, min(380, self._host.width() - 80))
        if "\n" not in message and text_w <= max_w:
            self._label.setWordWrap(False)
            self._label.setFixedWidth(text_w + 4)
        else:
            self._label.setWordWrap(True)
            self._label.setFixedWidth(max_w)
        self._banner.adjustSize()
        self._reposition()
        self._banner.show()
        self._banner.raise_()
        if duration_ms > 0:
            self._timer.start(duration_ms)

    def _reposition(self) -> None:
        hw = self._host.width()
        hh = self._host.height()
        bw = self._banner.width()
        bh = self._banner.height()
        x = max(16, hw - bw - 16)
        y = max(12, hh - bh - 92)
        self._banner.move(QPoint(x, y))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._host and event.type() == QEvent.Type.Resize:
            if self._banner.isVisible():
                self._reposition()
        elif watched is self._banner and event.type() == QEvent.Type.MouseButtonPress:
            self._timer.stop()
            cb = self._on_click
            self._on_click = None
            self._banner.hide()
            if cb is not None:
                cb()
            return True
        return super().eventFilter(watched, event)


class TwoLineItemDelegate(QStyledItemDelegate):
    """Paints compact two-line cells (optional icon tile + bold title + muted subtitle)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._is_dark = False
        self._muted_color = QColor("#71717A")
        self._dimmed_color = QColor("#9CA3AF")
        self._badge_bg = QColor("#F1F3F5")
        self._accent_color = QColor("#007AFF")
        self._success_color = QColor("#34C759")
        self._warning_color = QColor("#FF9F0A")
        self._error_color = QColor("#FF3B30")
        self._font_px = 12

    def set_palette_colors(
        self,
        *,
        is_dark: bool,
        muted_hex: str,
        font_px: int = 12,
        accent_hex: str = "#007AFF",
        success_hex: str | None = None,
        warning_hex: str | None = None,
        error_hex: str | None = None,
    ) -> None:
        self._is_dark = is_dark
        self._muted_color = QColor(muted_hex)
        self._dimmed_color = QColor("#6E737D") if is_dark else QColor("#9CA3AF")
        self._badge_bg = QColor("#2C2C2E") if is_dark else QColor("#F1F3F5")
        self._accent_color = QColor(accent_hex)
        if success_hex:
            self._success_color = QColor(success_hex)
        if warning_hex:
            self._warning_color = QColor(warning_hex)
        if error_hex:
            self._error_color = QColor(error_hex)
        self._font_px = 14 if font_px == 14 else 12

    def _resolve_token_color(self, raw: Any, *, fallback: QColor) -> QColor:
        if not raw:
            return fallback
        key = str(raw)
        token_map = {
            "accent": self._accent_color,
            "muted": self._muted_color,
            "success": self._success_color,
            "warning": self._warning_color,
            "error": self._error_color,
        }
        if key in token_map:
            return token_map[key]
        return QColor(key)

    def sizeHint(self, option: QStyleOptionViewItem, index: Any) -> QSize:
        base = super().sizeHint(option, index)
        if index.data(ROLE_PRIMARY):
            min_h = 56 if self._font_px >= 14 else 52
            return QSize(base.width(), max(min_h, base.height()))
        return base

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: Any) -> None:
        primary = index.data(ROLE_PRIMARY)
        if not primary:
            super().paint(painter, option, index)
            return

        subtitle = str(index.data(ROLE_SUBTITLE) or "")
        dimmed = bool(index.data(ROLE_DIMMED))
        icon_name = index.data(ROLE_ICON_NAME)
        icon_color = self._resolve_token_color(index.data(ROLE_ICON_COLOR), fallback=self._muted_color).name()
        primary_color_raw = index.data(ROLE_PRIMARY_COLOR)

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = opt.rect.adjusted(12, 8, -12, -8)
        is_selected = bool(opt.state & QStyle.StateFlag.State_Selected)

        if is_selected and index.column() in (0, 1):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._accent_color)
            bar_h = max(16.0, float(opt.rect.height()) - 14.0)
            bar_y = float(opt.rect.top()) + (float(opt.rect.height()) - bar_h) / 2.0
            painter.drawRoundedRect(QRectF(float(opt.rect.left()) + 2.0, bar_y, 3.0, bar_h), 1.5, 1.5)

        if icon_name:
            badge_sz = 32
            bx = rect.left()
            by = rect.top() + (rect.height() - badge_sz) // 2
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._badge_bg)
            painter.drawRoundedRect(QRectF(float(bx), float(by), float(badge_sz), float(badge_sz)), 8.0, 8.0)
            pm = make_pixmap(str(icon_name), icon_color, size=16)
            painter.drawPixmap(bx + (badge_sz - 16) // 2, by + (badge_sz - 16) // 2, pm)
            rect = rect.adjusted(badge_sz + 12, 0, 0, 0)

        primary_font = QFont(opt.font)
        primary_font.setPixelSize(self._font_px)
        primary_font.setWeight(QFont.Weight.DemiBold)
        sub_font = QFont(opt.font)
        sub_font.setPixelSize(max(12, self._font_px - 1))

        if dimmed and not is_selected:
            p_color = self._dimmed_color
            s_color = self._dimmed_color
        else:
            if primary_color_raw:
                p_color = self._resolve_token_color(primary_color_raw, fallback=opt.palette.text().color())
            else:
                p_color = opt.palette.text().color()
            s_color = self._muted_color

        top_h = rect.height() // 2 if subtitle else rect.height()
        badge_text = str(index.data(ROLE_BADGE_TEXT) or "").strip()
        top_w = rect.width()

        if badge_text and top_w > 96:
            badge_font = QFont(opt.font)
            badge_font.setPixelSize(11)
            badge_font.setWeight(QFont.Weight.DemiBold)
            fm_badge = QFontMetrics(badge_font)
            bw = fm_badge.horizontalAdvance(badge_text) + 12
            bh = min(18, max(16, top_h - 2))
            bx = rect.right() - bw + 1
            by = rect.top() + (top_h - bh) // 2
            badge_col = self._resolve_token_color(index.data(ROLE_BADGE_COLOR), fallback=self._accent_color)
            badge_bg = QColor(badge_col)
            badge_bg.setAlpha(40 if self._is_dark else 26)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(badge_bg)
            painter.drawRoundedRect(QRectF(float(bx), float(by), float(bw), float(bh)), 4.0, 4.0)
            painter.setFont(badge_font)
            painter.setPen(badge_col)
            painter.drawText(QRect(bx, by, bw, bh), Qt.AlignmentFlag.AlignCenter, badge_text)
            top_w = max(24, rect.width() - bw - 8)

        top_rect = QRect(rect.left(), rect.top(), top_w, top_h)

        painter.setFont(primary_font)
        painter.setPen(p_color)
        fm_top = QFontMetrics(primary_font)
        elided_top = fm_top.elidedText(str(primary), Qt.TextElideMode.ElideRight, top_rect.width())
        painter.drawText(top_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_top)

        if subtitle:
            bot_rect = QRect(rect.left(), rect.top() + top_h, rect.width(), rect.height() - top_h)
            painter.setFont(sub_font)
            painter.setPen(s_color)
            fm_bot = QFontMetrics(sub_font)
            elided_bot = fm_bot.elidedText(subtitle, Qt.TextElideMode.ElideRight, bot_rect.width())
            painter.drawText(bot_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_bot)

        painter.restore()


class TaskProgressDelegate(QStyledItemDelegate):
    """Paints segmented progress track + percentage label."""

    SEGMENTS = 12

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._accent = QColor("#007AFF")
        self._success = QColor("#34C759")
        self._warning = QColor("#FF9F0A")
        self._error = QColor("#FF3B30")
        self._track = QColor("#E8E8EE")
        self._text = QColor("#6E6E73")

    def set_theme_colors(self, *, accent_hex: str, is_dark: bool, success_hex: str, warning_hex: str, error_hex: str) -> None:
        self._accent = QColor(accent_hex)
        self._success = QColor(success_hex)
        self._warning = QColor(warning_hex)
        self._error = QColor(error_hex)
        self._track = QColor("#3A3A3C") if is_dark else QColor("#E4E4E7")
        self._text = QColor("#98989F") if is_dark else QColor("#6E6E73")

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: Any) -> None:
        raw_pct = index.data(ROLE_PROGRESS)
        if raw_pct is None:
            super().paint(painter, option, index)
            return

        pct = max(0, min(100, int(raw_pct)))
        state = str(index.data(ROLE_TASK_STATE) or "pending")

        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        inner = opt.rect.adjusted(8, 8, -8, -8)
        label_w = 36
        bar_w = max(48, inner.width() - label_w - 8)
        bar_h = 4
        bar_y = inner.top() + (inner.height() - bar_h) / 2.0

        fill_color = {
            "done": self._success,
            "error": self._error,
            "skipped": self._warning,
            "active": self._accent,
        }.get(state, self._accent)
        if state == "pending" and pct == 0:
            fill_color = self._track

        filled_segs = int(round((pct / 100.0) * self.SEGMENTS))
        gap = 3.0 if bar_w < 96 else 4.0
        seg_w = max(2.0, (bar_w - gap * (self.SEGMENTS - 1)) / self.SEGMENTS)

        painter.setPen(Qt.PenStyle.NoPen)
        for i in range(self.SEGMENTS):
            sx = inner.left() + i * (seg_w + gap)
            painter.setBrush(fill_color if i < filled_segs else self._track)
            painter.drawRoundedRect(QRectF(sx, bar_y, seg_w, float(bar_h)), 2.0, 2.0)

        txt_rect = QRect(inner.left() + int(bar_w) + 8, inner.top(), label_w, inner.height())
        painter.setPen(self._text)
        painter.drawText(txt_rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{pct}%")
        painter.restore()


class ThemedDialog(QDialog):
    """Base modal dialog keeping Windows 10/11 native titlebar colors synced with ThemePalette."""

    def __init__(self, palette: ThemePalette | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._palette: ThemePalette | None = palette
        self._standalone_click_filter: GlobalFocusClickOutsideFilter | None = None
        if parent is None and palette is not None:
            from PySide6.QtWidgets import QApplication
            from .theme import build_app_qss

            qapp = QApplication.instance()
            if not isinstance(qapp, QApplication) or not qapp.styleSheet():
                self.setStyleSheet(build_app_qss(is_dark=palette.is_dark, accent_hex=palette.accent))

    def apply_titlebar_theme(self, palette: ThemePalette | None = None) -> None:
        if palette is not None:
            self._palette = palette
        if self._palette is None:
            return
        apply_windows_titlebar_theme(
            self,
            is_dark=self._palette.is_dark,
            caption_hex=self._palette.chrome,
            text_hex=self._palette.text,
            border_hex=self._palette.hairline,
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self.apply_titlebar_theme()
        if self._standalone_click_filter is None and not GlobalFocusClickOutsideFilter.has_active_instance():
            app = QApplication.instance()
            if isinstance(app, QApplication):
                self._standalone_click_filter = GlobalFocusClickOutsideFilter(None, parent=self)
                self._standalone_click_filter.install_on(app)

    def _uninstall_standalone_click_filter(self) -> None:
        flt = self._standalone_click_filter
        if flt is not None:
            self._standalone_click_filter = None
            app = QApplication.instance()
            if isinstance(app, QApplication):
                flt.uninstall_from(app)

    def hideEvent(self, event: Any) -> None:
        self._uninstall_standalone_click_filter()
        super().hideEvent(event)

    def closeEvent(self, event: Any) -> None:
        self._uninstall_standalone_click_filter()
        super().closeEvent(event)


class AccentSwatchButton(QAbstractButton):
    """Apple System Settings circular color swatch with crisp selection ring."""

    def __init__(
        self,
        color_hex: str,
        label: str,
        *,
        preset_default: str = "#007AFF",
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.color_hex = color_hex.upper() if color_hex else ""
        self._preset_default = preset_default
        self._is_dark = is_dark
        self.setCheckable(True)
        self.setFixedSize(24, 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(label)
        self.setAccessibleName(f"主題色：{label}")

    def set_preset_default(self, hex_color: str, *, is_dark: bool) -> None:
        self._preset_default = hex_color
        self._is_dark = is_dark
        self.update()

    def sizeHint(self) -> QSize:
        return QSize(24, 24)

    def paintEvent(self, event: QPaintEvent) -> None:
        _ = event
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        display_color = QColor(self.color_hex or self._preset_default)

        if self.isChecked():
            ring_pen = QPen(display_color, 2.0)
            p.setPen(ring_pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QRectF(2.0, 2.0, 20.0, 20.0))
        elif self.underMouse():
            hover_col = QColor(255, 255, 255, 70) if self._is_dark else QColor(0, 0, 0, 50)
            p.setPen(QPen(hover_col, 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QRectF(2.0, 2.0, 20.0, 20.0))

        inner_border = QColor(255, 255, 255, 45) if self._is_dark else QColor(0, 0, 0, 35)
        p.setPen(QPen(inner_border, 1.0))
        p.setBrush(display_color)
        p.drawEllipse(QRectF(4.5, 4.5, 15.0, 15.0))

        # Subtle center dot indicates "Follow Theme Preset" even if hue matches an explicit swatch
        if not self.color_hex:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#FFFFFF"))
            p.drawEllipse(QRectF(10.0, 10.0, 4.0, 4.0))
        p.end()


class AccentSwatchRow(QWidget):
    """Horizontal row of Apple circular accent swatches + Custom color picker button."""

    color_changed = Signal(str)

    def __init__(
        self,
        *,
        initial_color: str = "",
        preset_default: str = "#007AFF",
        is_dark: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TransparentWrap")
        self._color = initial_color.upper() if initial_color else ""
        self._preset_default = preset_default
        self._is_dark = is_dark
        self._swatches: list[AccentSwatchButton] = []

        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)

        for hex_val, label in ACCENT_COLOR_OPTIONS:
            sw = AccentSwatchButton(hex_val, label, preset_default=preset_default, is_dark=is_dark)
            sw.clicked.connect(lambda _checked=False, hx=sw.color_hex: self._on_swatch_clicked(hx))
            self._group.addButton(sw)
            self._swatches.append(sw)
            row.addWidget(sw)

        row.addSpacing(4)
        self.custom_btn = QPushButton("自訂")
        self.custom_btn.setFixedHeight(26)
        self.custom_btn.setCheckable(True)
        self.custom_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.custom_btn.setAccessibleName("選擇自訂主題色")
        self.custom_btn.clicked.connect(self._pick_custom_color)
        row.addWidget(self.custom_btn)

        self.set_color(self._color, emit=False)

    def current_color(self) -> str:
        return self._color

    def set_preset_default(self, hex_color: str, *, is_dark: bool = False) -> None:
        self._preset_default = hex_color
        self._is_dark = is_dark
        for sw in self._swatches:
            sw.set_preset_default(hex_color, is_dark=is_dark)
        self._sync_custom_btn()

    def set_color(self, hex_color: str, *, emit: bool = False) -> None:
        normalized = hex_color.strip().upper() if isinstance(hex_color, str) and hex_color.strip() else ""
        self._color = normalized
        matched = False
        self._group.setExclusive(False)
        for sw in self._swatches:
            hit = sw.color_hex == normalized
            sw.setChecked(hit)
            if hit:
                matched = True
        self._group.setExclusive(True)
        self.custom_btn.setChecked(bool(normalized) and not matched)
        self._sync_custom_btn()
        if emit:
            self.color_changed.emit(self._color)

    def _sync_custom_btn(self) -> None:
        is_custom = bool(self._color) and all(sw.color_hex != self._color for sw in self._swatches)
        if is_custom:
            self.custom_btn.setIcon(make_color_dot_icon(self._color, size=12))
            self.custom_btn.setChecked(True)
        else:
            self.custom_btn.setIcon(QIcon())
            self.custom_btn.setChecked(False)

    def _on_swatch_clicked(self, hex_color: str) -> None:
        self.set_color(hex_color, emit=True)

    def _pick_custom_color(self) -> None:
        initial = QColor(self._color or self._preset_default)
        chosen = QColorDialog.getColor(initial, self, "選擇自訂主題色")
        if chosen.isValid():
            self.set_color(chosen.name().upper(), emit=True)
        else:
            self._sync_custom_btn()


class DropOverlay(QFrame):
    """Non-blocking translucent drag-and-drop overlay displayed over MainWindow during file drags."""

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self._host = host
        self.setObjectName("DropOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setVisible(False)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.addStretch(1)

        card = QFrame()
        card.setObjectName("DropOverlayCard")
        card.setFixedWidth(360)
        card_row = QVBoxLayout(card)
        card_row.setContentsMargins(24, 24, 24, 24)
        card_row.setSpacing(8)
        card_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._icon_label = QLabel()
        self._icon_label.setFixedSize(40, 40)
        self._icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._title_label = QLabel("放開以載入檔案")
        self._title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title_label.setStyleSheet("font-size: 16px; font-weight: 700;")

        self._subtitle_label = QLabel("")
        self._subtitle_label.setObjectName("MutedLabel")
        self._subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._subtitle_label.setWordWrap(True)

        card_row.addWidget(self._icon_label, 0, Qt.AlignmentFlag.AlignHCenter)
        card_row.addWidget(self._title_label)
        card_row.addWidget(self._subtitle_label)

        outer.addWidget(card, 0, Qt.AlignmentFlag.AlignHCenter)
        outer.addStretch(1)
        host.installEventFilter(self)

    def show_hint(
        self,
        title: str,
        subtitle: str,
        *,
        icon_name: str = "folder",
        icon_color: str = "#007AFF",
    ) -> None:
        self._icon_label.setPixmap(make_pixmap(icon_name, icon_color, size=32))
        self._title_label.setText(title)
        self._subtitle_label.setText(subtitle)
        self.setGeometry(self._host.rect())
        self.show()
        self.raise_()

    def hide_hint(self) -> None:
        self.hide()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._host and event.type() == QEvent.Type.Resize and self.isVisible():
            self.setGeometry(self._host.rect())
        return super().eventFilter(watched, event)


class ClipDrawerFrame(QFrame):
    """Side drawer frame that holds an inner widget at a fixed width while sliding smoothly."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._inner: QWidget | None = None
        self._slide_width: int | None = None

    def set_inner(self, inner: QWidget) -> None:
        self._inner = inner
        inner.setParent(self)
        self._sync_inner_geometry()

    def begin_slide(self, content_width: int) -> None:
        self._slide_width = max(440, int(content_width))
        self.setMinimumWidth(0)
        self.updateGeometry()
        self._sync_inner_geometry()

    def end_slide(self, *, visible: bool) -> None:
        self._slide_width = None
        self.setMaximumWidth(16777215)
        self.setMinimumWidth(440)
        self.setVisible(visible)
        self.updateGeometry()
        self._sync_inner_geometry()

    def sizeHint(self) -> QSize:
        if self._inner is not None:
            return self._inner.sizeHint()
        return super().sizeHint()

    def minimumSizeHint(self) -> QSize:
        if self._slide_width is not None:
            return QSize(0, 0)
        if self._inner is not None:
            return self._inner.minimumSizeHint()
        return super().minimumSizeHint()

    def _sync_inner_geometry(self) -> None:
        if self._inner is None:
            return
        cr = self.contentsRect()
        target_w = cr.width() if self._slide_width is None else max(0, self._slide_width - cr.x())
        self._inner.setGeometry(cr.x(), cr.y(), target_w, max(0, cr.height()))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_inner_geometry()


_OFFSET_INPUT_RE = re.compile(r"^[+-]?\d*(?:\.\d{0,2})?$")


class StyledMenu(QMenu):
    """QMenu with translucent frameless window flags so rounded QSS borders never clip corners on Windows."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)


class SafeComboBox(QComboBox):
    """QComboBox that ignores accidental mouse-wheel changes and renders clean unclipped rounded popups."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._popup_configured = False

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()

    def _configure_popup_frame(self) -> None:
        view = self.view()
        if view is not None:
            view.setFrameShape(QFrame.Shape.NoFrame)
            view.setTextElideMode(Qt.TextElideMode.ElideRight)
            view.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
            container = view.parentWidget()
            if container is not None and not self._popup_configured:
                container.setObjectName("ComboPopupContainer")
                container.setWindowFlags(
                    container.windowFlags()
                    | Qt.WindowType.FramelessWindowHint
                    | Qt.WindowType.NoDropShadowWindowHint
                )
                container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
                container.setFrameShape(QFrame.Shape.NoFrame)
                lay = container.layout()
                if lay is not None:
                    lay.setContentsMargins(0, 0, 0, 0)
                    lay.setSpacing(0)
                self._popup_configured = True

    def _sync_popup_selection_to_current(self) -> None:
        """Reset popup view selection and current index strictly to the combo's active item."""
        view = self.view()
        if view is None:
            return
        cur = self.currentIndex()
        if self.isEditable():
            cur_txt = self.currentText()
            if not (0 <= cur < self.count() and self.itemText(cur) == cur_txt):
                cur = self.findText(cur_txt)
        sel = view.selectionModel()
        if 0 <= cur < self.count():
            idx = self.model().index(cur, self.modelColumn(), self.rootModelIndex())
            if sel is not None:
                sel.setCurrentIndex(
                    idx,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                )
            view.setCurrentIndex(idx)
            view.scrollTo(idx, QAbstractItemView.ScrollHint.PositionAtCenter)
        else:
            if sel is not None:
                sel.clearSelection()
            view.setCurrentIndex(QModelIndex())
        vp = view.viewport()
        if vp is not None:
            vp.update()

    def _clear_popup_hover(self) -> None:
        view = self.view()
        if view is None:
            return
        vp = view.viewport()
        if vp is not None:
            QApplication.sendEvent(vp, QEvent(QEvent.Type.Leave))
        QApplication.sendEvent(view, QEvent(QEvent.Type.Leave))

    def showPopup(self) -> None:
        self._configure_popup_frame()
        self._clear_popup_hover()
        self._sync_popup_selection_to_current()
        super().showPopup()
        view = self.view()
        if view is None:
            return
        container = view.parentWidget()
        if container is None:
            return
        visible_count = min(self.count(), self.maxVisibleItems())
        target_w = max(container.width(), self.width())
        target_h = container.height()
        if visible_count > 0:
            fm_self = QFontMetrics(self.font())
            fm_view = QFontMetrics(view.font())
            max_text_w = max(
                (
                    max(
                        fm_self.horizontalAdvance(self.itemText(i)),
                        fm_view.horizontalAdvance(self.itemText(i)),
                    )
                    for i in range(self.count())
                ),
                default=0,
            )
            sb_extra = 16 if self.count() > self.maxVisibleItems() else 0
            # QSS 4px*2 view padding + 8px*2 item padding + 2px border + CJK/semibold margin
            needed_w = max_text_w + 46 + sb_extra
            screen = self.screen()
            max_screen_w = (screen.availableGeometry().width() - 24) if screen is not None else 640
            target_w = min(max_screen_w, max(target_w, needed_w))
            row_h = max(28, view.sizeHintForRow(0))
            # Account for QSS 4px top+bottom padding + 1px top+bottom border + 2px clearance
            needed_h = visible_count * row_h + 12
            target_h = max(target_h, needed_h)
        if container.width() != target_w or container.height() != target_h:
            container.resize(target_w, target_h)
            view.resize(container.size())
        combo_tl = self.mapToGlobal(QPoint(0, 0))
        combo_bottom = combo_tl.y() + self.height()
        new_x = container.x()
        new_y = combo_bottom + 2 if container.y() >= combo_bottom - 2 else container.y()
        if target_w > self.width():
            # Right-align when widening would push past the window or screen right edge
            win = self.window()
            win_right = (win.mapToGlobal(QPoint(win.width(), 0)).x() - 8) if win is not None else None
            screen = self.screen()
            scr_right = (screen.availableGeometry().right() - 8) if screen is not None else None
            bound_right = min(v for v in (win_right, scr_right) if v is not None) if (win_right or scr_right) else None
            if bound_right is not None and new_x + target_w > bound_right:
                new_x = combo_tl.x() + self.width() - target_w
                if screen is not None:
                    new_x = max(screen.availableGeometry().left() + 8, new_x)
        if new_x != container.x() or new_y != container.y():
            container.move(new_x, new_y)
        self._sync_popup_selection_to_current()

    def hidePopup(self) -> None:
        super().hidePopup()
        self._clear_popup_hover()
        # Do NOT reset view.currentIndex() here: Qt6 emits itemSelected(view.currentIndex()) right after hidePopup().
        if self.hasFocus():
            self.clearFocus()
        le = self.lineEdit()
        if le is not None and le.hasFocus():
            le.clearFocus()


class SafeDoubleSpinBox(QDoubleSpinBox):
    """QDoubleSpinBox that ignores mouse wheel when not focused to prevent accidental edits."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self.hasFocus():
            event.ignore()
            return
        super().wheelEvent(event)


class QualityBadgeButton(SafeComboBox):
    """Color-coded quality badge sharing SafeComboBox's unified dropdown popup and animation."""

    option_selected = Signal(int)

    def __init__(self, text: str = "未選取歌曲", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QualityBadge")
        self.setProperty("qualityState", "neutral")
        self.setProperty("hasDropdown", "false")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._display_text = text
        self.activated.connect(self._on_activated)

    def text(self) -> str:
        return self._display_text

    def setText(self, text: str) -> None:
        self._display_text = str(text)
        self.update()

    @property
    def has_dropdown(self) -> bool:
        return self.count() >= 2

    def option_count(self) -> int:
        return self.count()

    def current_index(self) -> int:
        return self.currentIndex()

    def option_text(self, index: int) -> str:
        if 0 <= index < self.count():
            return self.itemText(index)
        return ""

    def option_data(self, index: int) -> Any:
        if 0 <= index < self.count():
            return self.itemData(index)
        return None

    def set_options(self, items: list[tuple[str, Any]], current_index: int = 0) -> None:
        self.blockSignals(True)
        self.clear()
        for label, data in items:
            self.addItem(label, data)
        if items:
            idx = current_index if 0 <= current_index < len(items) else 0
            self.setCurrentIndex(idx)
        else:
            self.setCurrentIndex(-1)
        self.blockSignals(False)
        set_widget_prop(self, "hasDropdown", "true" if self.has_dropdown else "false")
        self.setCursor(Qt.CursorShape.PointingHandCursor if self.has_dropdown else Qt.CursorShape.ArrowCursor)
        self.update()

    def select_option(self, index: int, *, emit: bool = True) -> None:
        if not (0 <= index < self.count()):
            return
        self.blockSignals(True)
        self.setCurrentIndex(index)
        self.blockSignals(False)
        self.update()
        if emit:
            self.option_selected.emit(index)

    def _on_activated(self, index: int) -> None:
        if 0 <= index < self.count():
            self.option_selected.emit(index)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.has_dropdown:
            event.ignore()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self.has_dropdown:
            event.ignore()
            return
        super().keyPressEvent(event)

    def showPopup(self) -> None:
        if not self.has_dropdown:
            return
        super().showPopup()

    def paintEvent(self, event: QPaintEvent) -> None:
        _ = event
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        opt.currentText = ""
        opt.subControls = QStyle.SubControl.SC_ComboBoxFrame
        self.style().drawComplexControl(QStyle.ComplexControl.CC_ComboBox, opt, p, self)

        left_pad = 10
        right_pad = 28 if self.has_dropdown else 10
        text_rect = QRect(left_pad, 0, max(0, self.width() - left_pad - right_pad), self.height())
        fg = opt.palette.buttonText().color()
        p.setPen(fg)
        p.setFont(self.font())
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._display_text, Qt.TextElideMode.ElideRight, text_rect.width())
        p.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)

        if self.has_dropdown:
            pm = make_pixmap("chevron_down", fg.name(), size=12)
            p.drawPixmap(self.width() - 22, (self.height() - 12) // 2, pm)
        p.end()


class LyricOffsetSpinBox(SafeDoubleSpinBox):
    """Compact 28px lyric delay adjuster: defaults to +0 秒, 0.1s per step, supports manual input."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CompactSpin")
        self.setRange(-60.0, 60.0)
        self.setDecimals(1)
        self.setSingleStep(0.1)
        self.setSuffix(" 秒")
        self.setKeyboardTracking(False)
        self.setFixedWidth(92)
        self.setAccessibleName("歌詞時間延遲（秒）")
        self.setToolTip("歌詞延遲 · 步進 0.1 秒")
        self.setValue(0.0)

    def textFromValue(self, value: float) -> str:
        if abs(value) < 1e-6:
            return "+0"
        return f"{value:+.1f}"

    def valueFromText(self, text: str) -> float:
        raw = text.strip()
        if raw.endswith(("s", "S", "秒")):
            raw = raw[:-1].strip()
        if not raw or raw in ("+", "-", ".", "+.", "-."):
            return 0.0
        try:
            val = float(raw)
        except ValueError:
            return 0.0
        return 0.0 if abs(val) < 1e-6 else round(val, 1)

    def validate(self, text: str, pos: int) -> tuple[QValidator.State, str, int]:
        raw = text.strip()
        if raw.endswith(("s", "S", "秒")):
            raw = raw[:-1].strip()
        if raw in ("", "+", "-", ".", "+.", "-."):
            return (QValidator.State.Intermediate, text, pos)
        if not _OFFSET_INPUT_RE.fullmatch(raw):
            return (QValidator.State.Invalid, text, pos)
        if raw.endswith("."):
            return (QValidator.State.Intermediate, text, pos)
        try:
            val = float(raw)
        except ValueError:
            return (QValidator.State.Invalid, text, pos)
        if val < self.minimum() or val > self.maximum():
            return (QValidator.State.Intermediate, text, pos)
        return (QValidator.State.Acceptable, text, pos)

    def stepBy(self, steps: int) -> None:
        cur_tenths = round(self.value() * 10)
        next_val = max(self.minimum(), min(self.maximum(), (cur_tenths + int(steps)) / 10.0))
        if abs(next_val) < 1e-6:
            next_val = 0.0
        self.setValue(next_val)


class SearchHistoryPopup(QFrame):
    """In-window floating dropdown showing recent searches with click-to-search, per-item remove, and scrolling."""

    MAX_VISIBLE_ROWS = 6
    ROW_HEIGHT = 32

    query_selected = Signal(str)
    query_removed = Signal(str)
    clear_all_requested = Signal()

    def __init__(self, host: QWidget) -> None:
        super().__init__(host)
        self._host = host
        self.setObjectName("SearchHistoryPopup")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

        self._anchor: QWidget | None = None
        self._icon_color = "#71717A"
        self._queries: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._header = QFrame()
        self._header.setObjectName("SearchHistoryHeader")
        self._header.setFixedHeight(28)
        hdr = QHBoxLayout(self._header)
        hdr.setContentsMargins(10, 0, 8, 0)
        hdr.setSpacing(8)
        hdr_title = QLabel("最近搜尋")
        hdr_title.setObjectName("MutedLabel")
        self.clear_all_btn = QPushButton("清除全部")
        self.clear_all_btn.setObjectName("SearchHistoryClearBtn")
        self.clear_all_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.clear_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_all_btn.clicked.connect(self.clear_all_requested.emit)
        hdr.addWidget(hdr_title)
        hdr.addStretch(1)
        hdr.addWidget(self.clear_all_btn)
        root.addWidget(self._header)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("SearchHistoryList")
        self.list_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.list_widget.setUniformItemSizes(True)
        self.list_widget.itemClicked.connect(self._on_item_clicked)
        root.addWidget(self.list_widget, 1)

    @property
    def anchor_widget(self) -> QWidget | None:
        return self._anchor

    def set_icon_color(self, color_hex: str) -> None:
        self._icon_color = color_hex
        if self._queries:
            self._rebuild_rows(self._queries)

    def current_query(self) -> str:
        item = self.list_widget.currentItem()
        if item is None:
            return ""
        return str(item.data(Qt.ItemDataRole.UserRole) or "")

    def move_selection(self, delta: int) -> None:
        count = self.list_widget.count()
        if count <= 0:
            return
        cur = self.list_widget.currentRow()
        if cur < 0:
            nxt = 0 if delta > 0 else count - 1
        else:
            nxt = (cur + delta) % count
        self.list_widget.setCurrentRow(nxt)

    def _rebuild_rows(self, queries: list[str], *, popup_width: int | None = None) -> None:
        self._queries = list(queries)
        self.list_widget.clear()
        clock_pm = make_pixmap("clock", self._icon_color, size=14)
        remove_icon = make_icon("x", self._icon_color, size=12)
        eff_w = popup_width if popup_width is not None else max(240, self.width())
        max_text_w = max(80, eff_w - 72)
        fm = QFontMetrics(self.font())

        for query in self._queries:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, query)
            item.setToolTip(query)
            item.setSizeHint(QSize(0, self.ROW_HEIGHT))
            self.list_widget.addItem(item)

            row_w = QWidget()
            row_w.setObjectName("TransparentWrap")
            row_w.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            row_w.setCursor(Qt.CursorShape.PointingHandCursor)
            row = QHBoxLayout(row_w)
            row.setContentsMargins(8, 0, 4, 0)
            row.setSpacing(8)

            icon_lbl = QLabel()
            icon_lbl.setFixedSize(16, 16)
            icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon_lbl.setPixmap(clock_pm)
            icon_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

            elided = fm.elidedText(query, Qt.TextElideMode.ElideRight, max_text_w)
            text_lbl = QLabel(elided)
            text_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            text_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

            rm_btn = QPushButton()
            rm_btn.setObjectName("HistoryRowRemoveBtn")
            rm_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            rm_btn.setFixedSize(22, 22)
            rm_btn.setIcon(remove_icon)
            rm_btn.setIconSize(QSize(12, 12))
            rm_btn.setToolTip("移除紀錄")
            rm_btn.setAccessibleName(f"移除搜尋紀錄 {query}")
            rm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rm_btn.clicked.connect(lambda _checked=False, q=query: self.query_removed.emit(q))

            row.addWidget(icon_lbl)
            row.addWidget(text_lbl, 1)
            row.addWidget(rm_btn)
            self.list_widget.setItemWidget(item, row_w)

        self.list_widget.setCurrentRow(-1)
        visible_rows = min(len(self._queries), self.MAX_VISIBLE_ROWS)
        list_h = visible_rows * self.ROW_HEIGHT + 8
        self.list_widget.setFixedHeight(list_h)
        self.setFixedHeight(self._header.height() + list_h + 2)

    def show_for(self, anchor: QWidget, queries: list[str]) -> bool:
        if not queries:
            self.hide()
            return False
        self._anchor = anchor
        width = max(120, anchor.width())
        self.setFixedWidth(width)
        self._rebuild_rows(queries, popup_width=width)
        pos = anchor.mapTo(self._host, QPoint(0, anchor.height() + 4))
        max_x = max(8, self._host.width() - width - 8)
        self.move(max(8, min(pos.x(), max_x)), pos.y())
        if not self.isVisible():
            self.show()
        self.raise_()
        return True

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        q = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
        if q:
            self.hide()
            self.query_selected.emit(q)


class MarqueeTitleButton(QAbstractButton):
    """Fixed-width clickable status label that smoothly loops long song titles with zero layout jitter."""

    _GAP_PX = 32
    _STEP_PX = 1
    _TICK_MS = 35
    _PAUSE_TICKS = 36

    def __init__(self, width: int = 168, height: int = 22, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(width, height)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._normal_color = QColor("#8E8E93")
        self._hover_color = QColor("#F5F5F7")
        self._hovered = False
        self._running = False
        self._offset = 0
        self._pause_remaining = self._PAUSE_TICKS
        self._text_w = 0
        self._timer = QTimer(self)
        self._timer.setInterval(self._TICK_MS)
        self._timer.timeout.connect(self._tick)

    @property
    def is_overflowing(self) -> bool:
        return self._text_w > max(0, self.width() - 8)

    def set_text_colors(self, *, normal_hex: str, hover_hex: str) -> None:
        self._normal_color = QColor(normal_hex)
        self._hover_color = QColor(hover_hex)
        self.update()

    def setText(self, text: str) -> None:  # noqa: N802
        clean = str(text or "")
        if clean == self.text():
            return
        super().setText(clean)
        self._recompute_metrics()
        self._offset = 0
        self._pause_remaining = self._PAUSE_TICKS
        self._sync_timer()
        self.update()

    def set_running(self, running: bool) -> None:
        self._running = bool(running)
        if not self._running:
            self._timer.stop()
        else:
            self._sync_timer()
        self.update()

    def _recompute_metrics(self) -> None:
        fm = QFontMetrics(self.font())
        self._text_w = fm.horizontalAdvance(self.text())

    def _sync_timer(self) -> None:
        should_run = (
            self._running
            and not self._hovered
            and self.isVisible()
            and self.is_overflowing
            and _can_animate_ui()
        )
        if should_run:
            if not self._timer.isActive():
                self._timer.start()
        elif self._timer.isActive():
            self._timer.stop()

    def _tick(self) -> None:
        if not self.isVisible() or not self._running or self._hovered or not self.is_overflowing:
            self._timer.stop()
            return
        if self._pause_remaining > 0:
            self._pause_remaining -= 1
            return
        cycle = self._text_w + self._GAP_PX
        self._offset = (self._offset + self._STEP_PX) % cycle
        if self._offset == 0:
            self._pause_remaining = self._PAUSE_TICKS
        self.update()

    def enterEvent(self, event: QEvent) -> None:  # noqa: N802
        self._hovered = True
        self._sync_timer()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        self._hovered = False
        self._sync_timer()
        self.update()
        super().leaveEvent(event)

    def showEvent(self, event: QEvent) -> None:  # noqa: N802
        super().showEvent(event)
        self._recompute_metrics()
        self._sync_timer()

    def hideEvent(self, event: QEvent) -> None:  # noqa: N802
        self._timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._recompute_metrics()
        self._sync_timer()

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        txt = self.text()
        if not txt:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        inner = self.rect().adjusted(4, 0, -4, 0)
        painter.setClipRect(inner)
        painter.setPen(self._hover_color if self._hovered else self._normal_color)
        fm = painter.fontMetrics()
        baseline_y = inner.top() + (inner.height() + fm.ascent() - fm.descent()) // 2
        if not self.is_overflowing:
            x = inner.right() - self._text_w if self._text_w <= inner.width() else inner.left()
            painter.drawText(max(inner.left(), x), baseline_y, txt)
        else:
            cycle = self._text_w + self._GAP_PX
            x1 = inner.left() - self._offset
            painter.drawText(x1, baseline_y, txt)
            x2 = x1 + cycle
            if x2 < inner.right():
                painter.drawText(x2, baseline_y, txt)
        painter.end()


class GlobalToolTipStyler(QObject):
    """Ensure Qt's native QTipLabel renders with translucent rounded corners and uniform borders across all windows."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._qss = ""

    def set_theme(self, pal: ThemePalette, *, base_font_px: int = 12) -> None:
        self._qss = build_tooltip_qss(pal, base_font_px=base_font_px)
        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        for tl in app.topLevelWidgets():
            if self._is_tooltip_label(tl):
                self._apply_to_label(tl, update_flags=False)

    @staticmethod
    def _is_tooltip_label(obj: QObject) -> bool:
        if not isinstance(obj, QLabel):
            return False
        if obj.objectName() == "qtooltip_label":
            return True
        return (obj.windowFlags() & Qt.WindowType.ToolTip) == Qt.WindowType.ToolTip

    def _apply_to_label(self, lbl: QLabel, *, update_flags: bool) -> None:
        if update_flags and not lbl.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground):
            lbl.setWindowFlags(
                lbl.windowFlags()
                | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.NoDropShadowWindowHint
            )
            lbl.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            lbl.setAutoFillBackground(False)
        if self._qss and lbl.styleSheet() != self._qss:
            lbl.setStyleSheet(self._qss)

    def eventFilter(
        self,
        obj: QObject,
        event: QEvent,
        _triggers: tuple[QEvent.Type, QEvent.Type] = (QEvent.Type.Polish, QEvent.Type.Show),
    ) -> bool:  # noqa: N802
        ev_type = event.type()
        if ev_type in _triggers and self._is_tooltip_label(obj):
            assert isinstance(obj, QLabel)
            if ev_type == QEvent.Type.Polish:
                self._apply_to_label(obj, update_flags=True)
            else:
                if self._qss and obj.styleSheet() != self._qss:
                    obj.setStyleSheet(self._qss)
                    obj.adjustSize()
        return False


class GlobalFocusClickOutsideFilter(QObject):
    """App-level mouse-press filter clearing focus from any input/select widget when clicking elsewhere."""

    _FOCUS_BLUR_TYPES = (QLineEdit, QPlainTextEdit, QTextEdit, QComboBox, QAbstractSpinBox)
    _OWNER_CONTAINER_TYPES = (SearchBox, QComboBox, QAbstractSpinBox)
    _active_count = 0

    def __init__(self, host: Any = None, parent: QObject | None = None) -> None:
        super().__init__(parent if parent is not None else host)
        self._host = host
        self._installed = False

    @classmethod
    def has_active_instance(cls) -> bool:
        return cls._active_count > 0

    def install_on(self, app: QApplication) -> None:
        if not self._installed:
            app.installEventFilter(self)
            self._installed = True
            type(self)._active_count += 1

    def uninstall_from(self, app: QApplication) -> None:
        if self._installed:
            app.removeEventFilter(self)
            self._installed = False
            type(self)._active_count = max(0, type(self)._active_count - 1)

    @staticmethod
    def _is_inside_menu(widget: QWidget) -> bool:
        cur: QWidget | None = widget
        while cur is not None:
            if isinstance(cur, QMenu):
                return True
            cur = cur.parentWidget()
        return False

    @classmethod
    def _focus_owner(cls, focus: QWidget) -> QWidget:
        parent = focus.parentWidget()
        if isinstance(parent, cls._OWNER_CONTAINER_TYPES):
            return parent
        return focus

    @staticmethod
    def _is_inside_combo_popup(combo: QComboBox, target: QWidget) -> bool:
        view = combo.view()
        if view is None:
            return False
        if target is view or view.isAncestorOf(target):
            return True
        container = view.parentWidget()
        return container is not None and (target is container or container.isAncestorOf(target))

    def eventFilter(self, obj: Any, event: Any) -> bool:  # noqa: N802
        if event.type() != QEvent.Type.MouseButtonPress:
            return False
        if not isinstance(obj, QWidget):
            return False

        host = self._host
        popup = getattr(host, "search_history_popup", None) if host is not None else None
        if popup is not None and popup.isVisible() and (obj is popup or popup.isAncestorOf(obj)):
            return False

        if not self._is_inside_menu(obj):
            focus = QApplication.focusWidget()
            if isinstance(focus, self._FOCUS_BLUR_TYPES):
                owner = self._focus_owner(focus)
                in_owner = obj is owner or owner.isAncestorOf(obj)
                in_combo_popup = isinstance(owner, QComboBox) and self._is_inside_combo_popup(owner, obj)
                if not in_owner and not in_combo_popup and obj.window() is owner.window():
                    focus.clearFocus()
                    if owner is not focus and owner.hasFocus():
                        owner.clearFocus()

        if host is not None and (obj is host or host.isAncestorOf(obj)):
            for sbox in getattr(host, "_all_search_boxes", ()):
                if sbox.edit.hasFocus() and obj is not sbox and not sbox.isAncestorOf(obj):
                    sbox.edit.clearFocus()
            if popup is not None and popup.isVisible():
                anchor = popup.anchor_widget
                if anchor is None or (obj is not anchor and not anchor.isAncestorOf(obj)):
                    host._hide_search_history_popup()
        return False
