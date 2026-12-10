"""Secondary modal dialogs: CoverLightboxDialog, UpdateDialog, CloseConfirmDialog, and GDCustomSourceDialog."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QRectF, Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from ..config import get_app_root
from ..formatting import format_bytes, format_speed
from ..models import (
    GD_QUALITY_OPTIONS,
    GD_SOURCE_CATALOG,
    CloseBehavior,
    CoverArt,
    normalize_gd_source_id,
)
from ..updater import APP_VERSION, ReleaseInfo, download_update_asset, install_update_and_restart
from .icons import make_pixmap
from .theme import ThemePalette
from .widgets import RoundedProgressBar, SafeComboBox, ThemedDialog
from .workers import TaskWorker


def _rounded_large_cover(pix: QPixmap, max_side: int = 384, radius: int = 12) -> QPixmap:
    dpr = 2
    scaled = pix.scaled(
        max_side * dpr,
        max_side * dpr,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
    out = QPixmap(scaled.size())
    out.fill(Qt.GlobalColor.transparent)
    out.setDevicePixelRatio(float(dpr))
    w_pt = scaled.width() / dpr
    h_pt = scaled.height() / dpr
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    path = QPainterPath()
    path.addRoundedRect(0.0, 0.0, w_pt, h_pt, float(radius), float(radius))
    p.setClipPath(path)
    p.drawPixmap(
        QRectF(0.0, 0.0, w_pt, h_pt),
        scaled,
        QRectF(0.0, 0.0, float(scaled.width()), float(scaled.height())),
    )
    p.setClipping(False)
    p.setPen(QPen(QColor(128, 128, 128, 48), 1.0))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(QRectF(0.5, 0.5, w_pt - 1.0, h_pt - 1.0), float(radius), float(radius))
    p.end()
    return out


class CoverLightboxDialog(ThemedDialog):
    """Modal preview lightbox for full-size album cover inspection, download, and replacement."""

    def __init__(
        self,
        cover: CoverArt,
        palette: ThemePalette,
        *,
        on_download: Callable[[], None] | None = None,
        on_replace: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(palette, parent)
        self._on_download = on_download
        self._on_replace = on_replace
        self.setWindowTitle("專輯封面檢視")
        self.setMinimumWidth(440)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QWidget()
        body_vbox = QVBoxLayout(body)
        body_vbox.setContentsMargins(24, 24, 24, 20)
        body_vbox.setSpacing(12)

        img_card = QFrame()
        img_card.setObjectName("CoverLightboxCard")
        img_box = QVBoxLayout(img_card)
        img_box.setContentsMargins(12, 12, 12, 12)
        img_box.setAlignment(Qt.AlignmentFlag.AlignCenter)

        preview_lbl = QLabel()
        preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pix = QPixmap()
        if pix.loadFromData(cover.data):
            pm = _rounded_large_cover(pix, max_side=384, radius=12)
            preview_lbl.setPixmap(pm)
        else:
            preview_lbl.setText("無法預覽封面圖片")
        img_box.addWidget(preview_lbl)

        fmt = cover.mime.split("/")[-1].upper()
        info_lbl = QLabel(f"{cover.width} × {cover.height} · {fmt} · {format_bytes(len(cover.data))}")
        info_lbl.setObjectName("MutedLabel")
        info_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        body_vbox.addWidget(img_card)
        body_vbox.addWidget(info_lbl)
        root.addWidget(body, 1)

        footer = QFrame()
        footer.setObjectName("StatusBar")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(16, 12, 16, 12)
        foot.setSpacing(8)

        dl_btn = QPushButton("下載封面")
        dl_btn.clicked.connect(self._handle_download)
        self.download_btn = dl_btn

        rep_btn = QPushButton("更換封面...")
        rep_btn.clicked.connect(self._handle_replace)

        close_btn = QPushButton("關閉")
        close_btn.setObjectName("PrimaryButton")
        close_btn.clicked.connect(self.accept)

        foot.addWidget(dl_btn)
        foot.addWidget(rep_btn)
        foot.addStretch(1)
        foot.addWidget(close_btn)
        root.addWidget(footer)

    def _handle_download(self) -> None:
        if self._on_download is not None:
            self._on_download()

    def _handle_replace(self) -> None:
        self.accept()
        if self._on_replace is not None:
            self._on_replace()


class UpdateDialog(ThemedDialog):
    """Software update dialog with SHA-256 verification, progress bar, and auto-restart."""

    def __init__(
        self,
        release: ReleaseInfo,
        palette: ThemePalette,
        *,
        current_version: str = APP_VERSION,
        app_root: Path | None = None,
        is_frozen: bool | None = None,
        on_skip_version: Callable[[str], None] | None = None,
        on_restart_requested: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(palette, parent)
        self.release = release
        self._current_version = current_version
        self._app_root = app_root or get_app_root()
        self._is_frozen = bool(getattr(sys, "frozen", False)) if is_frozen is None else bool(is_frozen)
        self._on_skip = on_skip_version
        self._on_restart = on_restart_requested
        self._worker: TaskWorker | None = None

        self.setWindowTitle("軟體更新")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QWidget()
        vbox = QVBoxLayout(body)
        vbox.setContentsMargins(24, 20, 24, 20)
        vbox.setSpacing(12)

        hdr = QHBoxLayout()
        hdr.setSpacing(12)
        icon_lbl = QLabel()
        icon_lbl.setFixedSize(36, 36)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setPixmap(make_pixmap("arrow_up_circle", palette.accent, size=32))

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(4)
        self.heading_label = QLabel(f"發現新版本 v{release.version}")
        self.heading_label.setStyleSheet("font-size: 16px; font-weight: 700;")
        sub_txt = f"目前版本 v{current_version}"
        if release.title and release.title != release.tag_name:
            sub_txt = f"{sub_txt} · {release.title}"
        self.sub_label = QLabel(sub_txt)
        self.sub_label.setObjectName("MutedLabel")
        title_col.addWidget(self.heading_label)
        title_col.addWidget(self.sub_label)
        hdr.addWidget(icon_lbl)
        hdr.addLayout(title_col, 1)
        vbox.addLayout(hdr)

        self.notes_edit = QPlainTextEdit()
        self.notes_edit.setReadOnly(True)
        self.notes_edit.setMinimumHeight(160)
        self.notes_edit.setPlainText(release.body or "此版本包含效能優化與錯誤修正。")
        vbox.addWidget(self.notes_edit, 1)

        meta_parts: list[str] = []
        if release.asset_name:
            meta_parts.append(release.asset_name)
        if release.asset_size > 0:
            meta_parts.append(format_bytes(release.asset_size))
        if release.sha256_url:
            meta_parts.append("SHA-256 校驗")
        if release.asset_url and not self._is_frozen:
            meta_parts.append("原始碼模式請至 Releases 下載或執行 git pull")
        self.asset_info_label = QLabel(" · ".join(meta_parts) if meta_parts else "請前往 GitHub Releases 頁面檢視檔案")
        self.asset_info_label.setObjectName("MutedLabel")
        self.asset_info_label.setWordWrap(True)
        vbox.addWidget(self.asset_info_label)

        self.progress_bar = RoundedProgressBar()
        self.progress_bar.setObjectName("UpdateProgress")
        self.progress_bar.set_theme_colors(fill_hex=palette.accent, is_dark=palette.is_dark)
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        vbox.addWidget(self.progress_bar)

        self.dl_status_label = QLabel("")
        self.dl_status_label.setObjectName("MutedLabel")
        self.dl_status_label.setVisible(False)
        vbox.addWidget(self.dl_status_label)

        root.addWidget(body, 1)

        footer = QFrame()
        footer.setObjectName("StatusBar")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(16, 12, 16, 12)
        foot.setSpacing(8)

        self.skip_btn = QPushButton("略過此版本")
        self.skip_btn.clicked.connect(self._handle_skip)

        self.web_btn = QPushButton("開啟 GitHub 頁面" if release.from_fallback else "發行說明", footer)
        self.web_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.release.html_url)))

        self.later_btn = QPushButton("稍後提醒", footer)
        self.later_btn.clicked.connect(self.reject)

        self._can_auto_install = bool(release.asset_url) and self._is_frozen
        self.install_btn = QPushButton("下載並安裝" if self._can_auto_install else "前往下載頁面", footer)
        self.install_btn.setObjectName("PrimaryButton")
        self.install_btn.clicked.connect(self._handle_install_or_cancel)

        foot.addWidget(self.skip_btn)
        foot.addWidget(self.web_btn)
        self.web_btn.setVisible(bool(release.html_url))
        foot.addStretch(1)
        foot.addWidget(self.later_btn)
        foot.addWidget(self.install_btn)
        root.addWidget(footer)

    def _handle_skip(self) -> None:
        if self._on_skip is not None:
            self._on_skip(self.release.version)
        self.reject()

    def _handle_install_or_cancel(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self.install_btn.setEnabled(False)
            self.dl_status_label.setText("正在取消下載...")
            return

        if not self._can_auto_install:
            if self.release.html_url:
                QDesktopServices.openUrl(QUrl(self.release.html_url))
            self.accept()
            return

        self.skip_btn.setEnabled(False)
        self.later_btn.setEnabled(False)
        self.install_btn.setText("取消下載")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(True)
        self.dl_status_label.setText("正在連線下載更新套件...")
        self.dl_status_label.setVisible(True)

        dl_dir = Path(tempfile.gettempdir()) / "music_toolbox_updates"
        worker = TaskWorker(
            download_update_asset,
            self.release,
            dl_dir,
            parent=self,
        )
        worker.set_kwarg("progress_cb", worker.emit_progress)
        worker.set_kwarg("speed_cb", worker.emit_speed)
        worker.set_kwarg("cancel_event", worker.cancel_event)
        worker.status_changed.connect(self.dl_status_label.setText)
        worker.progress_changed.connect(self._on_download_progress)
        worker.speed_changed.connect(self._on_download_speed)
        worker.result_ready.connect(self._on_download_finished)
        worker.error_occurred.connect(self._on_download_error)
        worker.finished.connect(self._cleanup_worker)
        self._worker = worker
        worker.start()

    def _on_download_progress(self, cur: int, tot: int) -> None:
        if tot > 0:
            self.progress_bar.setRange(0, tot)
            self.progress_bar.setValue(max(0, min(tot, cur)))
        else:
            self.progress_bar.setRange(0, 0)

    def _on_download_speed(self, bps: float) -> None:
        if bps > 0:
            pct = self.progress_bar.value() if self.progress_bar.maximum() > 0 else 0
            self.dl_status_label.setText(f"正在下載更新套件... {pct}% ({format_speed(bps)})")

    def _on_download_finished(self, pkg_path: Path) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.dl_status_label.setText("正在解壓縮並準備自動重啟...")
        QApplication.processEvents()
        try:
            install_update_and_restart(
                pkg_path,
                app_root=self._app_root,
                is_frozen=self._is_frozen,
                cleanup_package=True,
            )
        except Exception as exc:
            self._on_download_failed(str(exc) or exc.__class__.__name__)
            return
        self.accept()
        if self._on_restart is not None:
            self._on_restart()

    def _on_download_error(self, msg: str) -> None:
        if self._worker is not None and self._worker.cancel_event.is_set():
            self._on_download_cancelled()
            return
        self._on_download_failed(msg)

    def _on_download_failed(self, msg: str) -> None:
        self.progress_bar.setVisible(False)
        self.dl_status_label.setText(f"更新失敗：{msg}")
        self.skip_btn.setEnabled(True)
        self.later_btn.setEnabled(True)
        self.install_btn.setEnabled(True)
        self.install_btn.setText("重試下載")

    def _on_download_cancelled(self) -> None:
        self.progress_bar.setVisible(False)
        self.dl_status_label.setText("已取消下載更新")
        self.skip_btn.setEnabled(True)
        self.later_btn.setEnabled(True)
        self.install_btn.setEnabled(True)
        self.install_btn.setText("下載並安裝")

    def _cleanup_worker(self) -> None:
        if self._worker is not None:
            self._worker.deleteLater()
            self._worker = None

    def closeEvent(self, event: Any) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            if not self._worker.wait(1500):
                self._worker.setParent(None)
        super().closeEvent(event)


class CloseConfirmDialog(ThemedDialog):
    """Standard desktop close confirmation dialog (minimize to tray vs exit + don't ask again)."""

    def __init__(
        self,
        palette: ThemePalette,
        *,
        has_active_task: bool = False,
        show_remember: bool = True,
        default_behavior: CloseBehavior = CloseBehavior.MINIMIZE_TO_TRAY,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(palette, parent)
        self._show_remember = bool(show_remember)
        self.setWindowTitle("關閉提示")
        self.setMinimumWidth(360)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QWidget()
        vbox = QVBoxLayout(body)
        vbox.setContentsMargins(24, 20, 24, 16)
        vbox.setSpacing(12)

        msg = "仍有任務進行中" if has_active_task else "關閉視窗時"
        self.prompt_label = QLabel(msg)
        self.prompt_label.setStyleSheet("font-weight: 600;")
        self.prompt_label.setWordWrap(True)
        vbox.addWidget(self.prompt_label)

        radio_col = QVBoxLayout()
        radio_col.setContentsMargins(0, 2, 0, 2)
        radio_col.setSpacing(6)
        self.tray_radio = QRadioButton("縮小至系統匣")
        self.exit_radio = QRadioButton("直接退出")
        if default_behavior == CloseBehavior.EXIT:
            self.exit_radio.setChecked(True)
        else:
            self.tray_radio.setChecked(True)
        radio_col.addWidget(self.tray_radio)
        radio_col.addWidget(self.exit_radio)
        vbox.addLayout(radio_col)

        if show_remember:
            vbox.addSpacing(2)
        self.remember_cb = QCheckBox("不再提示", body)
        self.remember_cb.setToolTip("可於設定中恢復提示")
        vbox.addWidget(self.remember_cb)
        self.remember_cb.setVisible(show_remember)

        root.addWidget(body, 1)

        footer = QFrame()
        footer.setObjectName("StatusBar")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(16, 12, 16, 12)
        foot.setSpacing(8)
        foot.addStretch(1)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)

        self.ok_btn = QPushButton("確定")
        self.ok_btn.setObjectName("PrimaryButton")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)

        foot.addWidget(self.cancel_btn)
        foot.addWidget(self.ok_btn)
        root.addWidget(footer)

    @property
    def selected_behavior(self) -> CloseBehavior:
        return CloseBehavior.EXIT if self.exit_radio.isChecked() else CloseBehavior.MINIMIZE_TO_TRAY

    @property
    def remember_choice(self) -> bool:
        return bool(self._show_remember and self.remember_cb.isChecked())


class GDCustomSourceDialog(ThemedDialog):
    """Modal dialog for picking custom GD Studio API music sources and target audio quality."""

    def __init__(
        self,
        custom_sources: list[str],
        audio_br: int,
        palette: ThemePalette,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(palette, parent)
        self.setWindowTitle("自訂 GD 搜尋音源與音質")
        self.setMinimumWidth(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        body = QWidget()
        vbox = QVBoxLayout(body)
        vbox.setContentsMargins(24, 20, 24, 16)
        vbox.setSpacing(14)

        active_set = {
            sid
            for sid in (normalize_gd_source_id(s) for s in custom_sources)
            if sid
        }
        known_ids = {sid for sid, _, _ in GD_SOURCE_CATALOG}
        extra_ids = [
            sid
            for sid in (normalize_gd_source_id(s) for s in custom_sources)
            if sid and sid not in known_ids
        ]

        self._source_checks: dict[str, QCheckBox] = {}

        source_grid = QGridLayout()
        source_grid.setContentsMargins(0, 0, 0, 0)
        source_grid.setHorizontalSpacing(16)
        source_grid.setVerticalSpacing(6)
        for col in range(3):
            source_grid.setColumnStretch(col, 1)

        stable_hdr = QLabel("常用音源", body)
        stable_hdr.setObjectName("SectionHeader")
        source_grid.addWidget(stable_hdr, 0, 0, 1, 3)

        stable_items = [(sid, lbl) for sid, lbl, is_stable in GD_SOURCE_CATALOG if is_stable]
        for idx, (sid, lbl) in enumerate(stable_items):
            cb = QCheckBox(f"{lbl} ({sid})" if lbl.lower() != sid else lbl, body)
            cb.setChecked(sid in active_set)
            cb.toggled.connect(self._update_ok_enabled)
            self._source_checks[sid] = cb
            source_grid.addWidget(cb, 1 + idx // 3, idx % 3)

        other_row_start = 1 + (len(stable_items) + 2) // 3
        other_hdr = QLabel("其他音源", body)
        other_hdr.setObjectName("SectionHeader")
        other_hdr.setContentsMargins(0, 8, 0, 0)
        source_grid.addWidget(other_hdr, other_row_start, 0, 1, 3)

        other_items = [(sid, lbl) for sid, lbl, is_stable in GD_SOURCE_CATALOG if not is_stable]
        for idx, (sid, lbl) in enumerate(other_items):
            cb = QCheckBox(f"{lbl} ({sid})" if lbl.lower() != sid else lbl, body)
            cb.setChecked(sid in active_set)
            cb.toggled.connect(self._update_ok_enabled)
            self._source_checks[sid] = cb
            source_grid.addWidget(cb, other_row_start + 1 + idx // 3, idx % 3)

        vbox.addLayout(source_grid)

        extra_hdr = QLabel("額外來源代碼（選填）", body)
        extra_hdr.setObjectName("SectionHeader")
        vbox.addWidget(extra_hdr)

        self.extra_sources_edit = QLineEdit(", ".join(extra_ids))
        self.extra_sources_edit.setPlaceholderText("例：embeat, netease_album")
        self.extra_sources_edit.setAccessibleName("自訂額外 GD 來源代碼")
        self.extra_sources_edit.textChanged.connect(self._update_ok_enabled)
        vbox.addWidget(self.extra_sources_edit)

        qual_row = QHBoxLayout()
        qual_row.setContentsMargins(0, 4, 0, 0)
        qual_row.setSpacing(12)
        qual_lbl = QLabel("目標音質")
        qual_lbl.setObjectName("SectionHeader")
        self.quality_combo = SafeComboBox()
        self.quality_combo.setAccessibleName("GD 目標音質")
        self.quality_combo.setMinimumWidth(200)
        for br_val, full_lbl, _short in GD_QUALITY_OPTIONS:
            self.quality_combo.addItem(full_lbl, br_val)
        q_idx = self.quality_combo.findData(audio_br)
        self.quality_combo.setCurrentIndex(q_idx if q_idx >= 0 else 0)
        qual_row.addWidget(qual_lbl)
        qual_row.addStretch(1)
        qual_row.addWidget(self.quality_combo)
        vbox.addLayout(qual_row)

        root.addWidget(body, 1)

        footer = QFrame()
        footer.setObjectName("StatusBar")
        foot = QHBoxLayout(footer)
        foot.setContentsMargins(16, 12, 16, 12)
        foot.setSpacing(8)

        self.reset_btn = QPushButton("重設預設")
        self.reset_btn.clicked.connect(self._reset_defaults)
        foot.addWidget(self.reset_btn)
        foot.addStretch(1)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)

        self.ok_btn = QPushButton("套用")
        self.ok_btn.setObjectName("PrimaryButton")
        self.ok_btn.setDefault(True)
        self.ok_btn.clicked.connect(self.accept)

        foot.addWidget(self.cancel_btn)
        foot.addWidget(self.ok_btn)
        root.addWidget(footer)

        self._update_ok_enabled()

    def _reset_defaults(self) -> None:
        for sid, cb in self._source_checks.items():
            cb.setChecked(sid in ("joox", "netease"))
        self.extra_sources_edit.clear()
        idx = self.quality_combo.findData(999)
        if idx >= 0:
            self.quality_combo.setCurrentIndex(idx)
        self._update_ok_enabled()

    def _update_ok_enabled(self) -> None:
        self.ok_btn.setEnabled(bool(self.selected_sources()))

    def selected_sources(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for sid, _lbl, _stable in GD_SOURCE_CATALOG:
            cb = self._source_checks.get(sid)
            if cb is not None and cb.isChecked() and sid not in seen:
                seen.add(sid)
                out.append(sid)
        raw_extra = self.extra_sources_edit.text().replace("，", ",")
        for part in raw_extra.split(","):
            sid = normalize_gd_source_id(part)
            if sid and sid not in seen:
                seen.add(sid)
                out.append(sid)
        return out

    def selected_br(self) -> int:
        return int(self.quality_combo.currentData() or 999)
