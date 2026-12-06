"""Status-bar API quota capsule, multi-stage progress bar, and search mode bar."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEasingCurve, QEvent, QPropertyAnimation, Qt, QTimer, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..formatting import format_bytes, format_speed
from .widgets import RoundedProgressBar

STAGE_LABELS: dict[str, str] = {
    "idle": "",
    "probing": "探測音質",
    "downloading": "下載中",
    "packaging": "封面／歌詞封裝",
    "done": "已完成",
    "error": "處理失敗",
}


def format_eta(remaining_bytes: int, speed_bps: float) -> str:
    """Format remaining download ETA into a compact Traditional Chinese string."""
    if remaining_bytes <= 0 or speed_bps <= 1.0:
        return ""
    sec = int(round(remaining_bytes / speed_bps))
    if sec < 60:
        return f"約 {max(1, sec)}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"約 {mins}m {rem:02d}s"
    hrs, mins = divmod(mins, 60)
    return f"約 {hrs}h {mins:02d}m"


class ApiQuotaCapsule(QFrame):
    """Minimal status-bar API quota pill (`API 42/45`) that morphs into cooldown or service-health retry pill."""

    retry_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ApiQuotaCapsule")
        self._used = 0
        self._limit = 45
        self._cooldown_sec = 0.0
        self._cooldown_total = 0.0
        self._next_release_sec = 0.0
        self._next_release_deadline = 0.0
        self._health_state = "ok"  # "ok" | "degraded" | "offline"
        self._health_reason = ""
        self._checking = False
        self._is_dark = False
        self._accent_hex = "#2563EB"
        self._state = "normal"

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(6)
        self.setFixedHeight(24)

        self.label = QLabel("API 0/45")
        self.label.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.label)

        self.bar = RoundedProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setFixedSize(36, 4)
        layout.addWidget(self.bar, 0, Qt.AlignmentFlag.AlignVCenter)

        self._bar_anim = QPropertyAnimation(self.bar, b"value", self)
        self._bar_anim.setDuration(160)
        self._bar_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_cooldown_tick)

        self.setToolTip("5 分鐘滑動額度")
        self._apply_visual_state()

    @property
    def visual_state(self) -> str:
        """Current visual severity: ``normal``, ``warning``, ``cooldown``, ``degraded``, or ``offline``."""
        return self._state

    def set_theme_colors(self, *, is_dark: bool, accent_hex: str) -> None:
        self._is_dark = is_dark
        self._accent_hex = accent_hex
        self._apply_visual_state()

    def set_checking(self, checking: bool) -> None:
        """Show transient retesting feedback while a manual health probe is in flight."""
        self._checking = bool(checking)
        self.setCursor(
            Qt.CursorShape.ArrowCursor
            if self._checking or self._health_state == "ok"
            else Qt.CursorShape.PointingHandCursor
        )
        self._apply_visual_state()

    def set_service_health(self, state: str, reason: str = "") -> None:
        """Reflect GD API availability (`ok`, `degraded`, `offline`) and enable click-to-recheck when degraded."""
        clean_state = state if state in ("ok", "degraded", "offline") else "ok"
        self._health_state = clean_state
        self._health_reason = reason.strip()
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if (clean_state != "ok" and not self._checking)
            else Qt.CursorShape.ArrowCursor
        )
        self._apply_visual_state()

    def mousePressEvent(self, event: Any) -> None:
        if self._health_state != "ok" and not self._checking:
            self.retry_requested.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    @staticmethod
    def _format_normal_tooltip(used: int, remaining_sec: float) -> str:
        if used > 0 and remaining_sec > 0.0:
            sec = max(1, int(round(remaining_sec)))
            rel_txt = f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"
            return f"5 分鐘滑動額度 · 約 {rel_txt} 後釋放"
        return "5 分鐘滑動額度"

    def event(self, ev: QEvent) -> bool:
        if (
            ev.type() == QEvent.Type.ToolTip
            and not self._checking
            and self._health_state == "ok"
            and self._cooldown_sec <= 0.0
            and self._used > 0
            and self._next_release_deadline > 0.0
        ):
            rem = max(0.0, self._next_release_deadline - time.monotonic())
            self.setToolTip(self._format_normal_tooltip(self._used, rem))
        return super().event(ev)

    def update_quota(
        self,
        used: int,
        limit: int,
        cooldown_sec: float = 0.0,
        *,
        next_release_sec: float = 0.0,
    ) -> None:
        self._used = max(0, int(used))
        self._limit = max(1, int(limit))
        self._next_release_sec = max(0.0, float(next_release_sec))
        self._next_release_deadline = (
            time.monotonic() + self._next_release_sec if self._next_release_sec > 0.0 else 0.0
        )
        cd = max(0.0, float(cooldown_sec))
        if cd > 0.0:
            self._cooldown_sec = cd
            if cd > self._cooldown_total or self._cooldown_total <= 0.0:
                self._cooldown_total = cd
            if not self._tick_timer.isActive():
                self._tick_timer.start()
        else:
            self._cooldown_sec = 0.0
            self._cooldown_total = 0.0
            if self._tick_timer.isActive():
                self._tick_timer.stop()
        self._apply_visual_state()

    def _on_cooldown_tick(self) -> None:
        self._cooldown_sec = max(0.0, self._cooldown_sec - 1.0)
        if self._cooldown_sec <= 0.0:
            self._cooldown_total = 0.0
            self._tick_timer.stop()
        self._apply_visual_state()

    def _animate_bar_to(self, target: int) -> None:
        clamped = max(0, min(100, int(target)))
        self._bar_anim.stop()
        self._bar_anim.setStartValue(self.bar.value())
        self._bar_anim.setEndValue(clamped)
        self._bar_anim.start()

    def _apply_visual_state(self) -> None:
        if self._checking:
            self._state = "checking"
            self.label.setText("重測中...")
            self.bar.setVisible(False)
            self.setToolTip("重測 GD API 連線中")
            fg = "#FCD34D" if self._is_dark else "#B45309"
            bg = "rgba(245, 158, 11, 0.16)" if self._is_dark else "rgba(245, 158, 11, 0.12)"
            chunk = "#F59E0B"
        elif self._health_state == "offline":
            self._state = "offline"
            self.label.setText("GD 異常")
            self.bar.setVisible(False)
            detail = f"（{self._health_reason}）" if self._health_reason else ""
            self.setToolTip(f"GD API 無法連線{detail}\n點擊重測")
            fg = "#FCA5A5" if self._is_dark else "#B91C1C"
            bg = "rgba(239, 68, 68, 0.16)" if self._is_dark else "rgba(239, 68, 68, 0.10)"
            chunk = "#EF4444"
        elif self._cooldown_sec > 0.0:
            self._state = "cooldown"
            self.bar.setVisible(True)
            sec_int = max(1, int(round(self._cooldown_sec)))
            self.label.setText(f"冷卻 {sec_int}s")
            self.setToolTip("達頻率上限，自動恢復中")
            pct = int(round((self._cooldown_sec / max(1.0, self._cooldown_total)) * 100))
            self._animate_bar_to(pct)
            fg = "#FCA5A5" if self._is_dark else "#B91C1C"
            bg = "rgba(239, 68, 68, 0.16)" if self._is_dark else "rgba(239, 68, 68, 0.10)"
            chunk = "#EF4444"
        elif self._health_state == "degraded":
            self._state = "degraded"
            self.bar.setVisible(False)
            self.label.setText("部分異常")
            detail = f"（{self._health_reason}）" if self._health_reason else ""
            self.setToolTip(f"部分音源異常{detail}\n點擊重測")
            fg = "#FCD34D" if self._is_dark else "#B45309"
            bg = "rgba(245, 158, 11, 0.16)" if self._is_dark else "rgba(245, 158, 11, 0.12)"
            chunk = "#F59E0B"
        else:
            self.bar.setVisible(True)
            self.setToolTip(self._format_normal_tooltip(self._used, self._next_release_sec))
            ratio = self._used / max(1, self._limit)
            remaining = max(0, self._limit - self._used)
            self.label.setText(f"API {self._used}/{self._limit}")
            self._animate_bar_to(int(round(ratio * 100)))
            if ratio >= 0.75 or remaining <= 8:
                self._state = "warning"
                fg = "#FCD34D" if self._is_dark else "#B45309"
                bg = "rgba(245, 158, 11, 0.16)" if self._is_dark else "rgba(245, 158, 11, 0.12)"
                chunk = "#F59E0B"
            else:
                self._state = "normal"
                fg = "#CBD5E1" if self._is_dark else "#475569"
                bg = "rgba(148, 163, 184, 0.12)" if self._is_dark else "rgba(15, 23, 42, 0.05)"
                chunk = self._accent_hex

        self.setStyleSheet(f"QFrame#ApiQuotaCapsule {{ background: {bg}; border-radius: 8px; }}")
        self.label.setStyleSheet(f"font-size: 12px; font-weight: 500; color: {fg}; background: transparent;")
        self.bar.set_theme_colors(fill_hex=chunk, is_dark=self._is_dark)


class MultiStageProgressBar(QFrame):
    """Compact multi-stage progress bar distinguishing probe -> download (speed + ETA) -> packaging."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("QueueStageBar")
        self._stage = "idle"
        self._is_dark = False
        self._accent_hex = "#007AFF"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self.stage_label = QLabel("")
        self.stage_label.setObjectName("QueueStageTitle")
        self.detail_label = QLabel("")
        self.detail_label.setObjectName("MutedLabel")
        top.addWidget(self.stage_label)
        top.addStretch(1)
        top.addWidget(self.detail_label)
        layout.addLayout(top)

        self.progress_bar = RoundedProgressBar()
        self.progress_bar.setObjectName("SlimProgress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedHeight(8)
        layout.addWidget(self.progress_bar)

        self._anim = QPropertyAnimation(self.progress_bar, b"value", self)
        self._anim.setDuration(150)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def set_theme_colors(self, *, is_dark: bool, accent_hex: str) -> None:
        self._is_dark = is_dark
        self._accent_hex = accent_hex
        self.stage_label.setStyleSheet(f"font-size: 12px; font-weight: 600; color: {accent_hex};")
        self.progress_bar.set_theme_colors(fill_hex=accent_hex, is_dark=is_dark)

    @property
    def current_stage(self) -> str:
        return self._stage

    def set_stage(
        self,
        stage: str,
        *,
        progress: int = 0,
        speed_bps: float = 0.0,
        downloaded_bytes: int = 0,
        total_bytes: int = 0,
        track_name: str = "",
    ) -> None:
        self._stage = stage
        base_label = STAGE_LABELS.get(stage, stage)
        self.stage_label.setText(f"{base_label} · {track_name}" if track_name else base_label)

        if stage == "probing":
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText("驗證無損規格")
            return

        if stage == "packaging":
            self.progress_bar.setRange(0, 100)
            self._animate_to(95 if progress <= 0 else progress)
            self.detail_label.setText("嵌入原圖封面與逐字歌詞")
            return

        self.progress_bar.setRange(0, 100)
        clamped = max(0, min(100, int(progress)))
        self._animate_to(100 if stage == "done" else clamped)

        parts: list[str] = []
        if stage == "downloading":
            parts.append(f"{clamped}%")
        if speed_bps > 0:
            parts.append(format_speed(speed_bps))
        if downloaded_bytes > 0 and total_bytes > 0:
            parts.append(f"{format_bytes(downloaded_bytes)} / {format_bytes(total_bytes)}")
            eta = format_eta(max(0, total_bytes - downloaded_bytes), speed_bps)
            if eta:
                parts.append(eta)
        elif stage == "done":
            parts.append("100%")
        self.detail_label.setText(" · ".join(parts))

    def _animate_to(self, value: int) -> None:
        self._anim.stop()
        self._anim.setStartValue(self.progress_bar.value())
        self._anim.setEndValue(value)
        self._anim.start()

    def reset(self) -> None:
        self._anim.stop()
        self._stage = "idle"
        self.stage_label.setText("")
        self.detail_label.setText("")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)


class SearchModeCapsuleBar(QFrame):
    """Segmented mode pills (`單曲` / `專輯` / `歌單`) plus GD JSON import button & drag-drop target."""

    mode_changed = Signal(str)
    import_json_requested = Signal()
    json_file_dropped = Signal(Path)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SearchModeCapsuleBar")
        self.setAcceptDrops(True)
        self._mode = "track"

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 6, 12, 6)
        row.setSpacing(4)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}

        for key, label in (("track", "單曲"), ("album", "專輯"), ("playlist", "歌單")):
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setFixedHeight(24)
            btn.setObjectName("ModePillBtn")
            btn.clicked.connect(lambda _checked=False, k=key: self.set_mode(k))
            self._group.addButton(btn)
            self._buttons[key] = btn
            row.addWidget(btn)

        self._buttons["track"].setChecked(True)
        row.addStretch(1)

        self.import_json_btn = QPushButton("匯入 JSON")
        self.import_json_btn.setObjectName("ModeImportBtn")
        self.import_json_btn.setFixedHeight(24)
        self.import_json_btn.setToolTip("匯入或拖放 GD 網頁版／Solara JSON")
        self.import_json_btn.clicked.connect(self.import_json_requested.emit)
        row.addWidget(self.import_json_btn)

    @property
    def current_mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode not in self._buttons:
            return
        changed = mode != self._mode
        self._mode = mode
        self._buttons[mode].setChecked(True)
        if changed:
            self.mode_changed.emit(mode)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        md = event.mimeData()
        if md is not None and md.hasUrls():
            if any(u.isLocalFile() and u.toLocalFile().lower().endswith(".json") for u in md.urls()):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        md = event.mimeData()
        if md is None or not md.hasUrls():
            return
        for u in md.urls():
            if u.isLocalFile() and u.toLocalFile().lower().endswith(".json"):
                self.json_file_dropped.emit(Path(u.toLocalFile()))
                event.acceptProposedAction()
                return
