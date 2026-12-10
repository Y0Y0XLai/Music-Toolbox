"""Apple-inspired categorized settings dialog with live theme preview and explicit Apply."""

from __future__ import annotations

import inspect
from dataclasses import replace
from typing import Callable

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..config import clear_app_caches, resolve_app_icon_path
from ..formatting import format_bytes
from ..logging_setup import get_log_dir
from ..models import (
    GD_PROBE_MODES,
    GD_QUALITY_OPTIONS,
    AppSettings,
    CloseBehavior,
    FileConflictPolicy,
    LyricsStyle,
    format_gd_sources_summary,
)
from ..pipeline import FILENAME_TEMPLATE_PRESETS, format_output_relative_path
from ..updater import APP_VERSION, DEFAULT_GITHUB_REPO
from .dialogs import GDCustomSourceDialog
from .icons import load_rounded_icon_pixmap, make_icon
from .theme import (
    UNIFIED_THEME_OPTIONS,
    _qss_icon_url,
    resolve_effective_accent,
    resolve_is_dark,
    resolve_theme_palette,
    settings_from_theme_id,
    theme_id_from_settings,
)
from .widgets import AccentSwatchRow, SafeComboBox, SafeDoubleSpinBox, ThemedDialog, ToggleSwitch


def _build_setting_row(
    title: str,
    control: QWidget,
    *,
    description: str = "",
    is_last: bool = False,
) -> QFrame:
    row = QFrame()
    row.setObjectName("SettingsRowLast" if is_last else "SettingsRow")
    hbox = QHBoxLayout(row)
    hbox.setContentsMargins(16, 12, 16, 12)
    hbox.setSpacing(16)

    text_col = QVBoxLayout()
    text_col.setContentsMargins(0, 0, 0, 0)
    text_col.setSpacing(2)
    text_col.setAlignment(Qt.AlignmentFlag.AlignVCenter)
    lbl_title = QLabel(title)
    lbl_title.setObjectName("SettingTitle")
    text_col.addWidget(lbl_title)
    if description:
        lbl_desc = QLabel(description)
        lbl_desc.setObjectName("SettingDesc")
        lbl_desc.setWordWrap(True)
        text_col.addWidget(lbl_desc)

    hbox.addLayout(text_col, 1)
    hbox.addWidget(control, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return row


def _build_group_card(header_title: str, rows: list[QFrame]) -> QWidget:
    wrapper = QWidget()
    wrapper.setObjectName("TransparentWrap")
    vbox = QVBoxLayout(wrapper)
    vbox.setContentsMargins(0, 0, 0, 0)
    vbox.setSpacing(8)

    hdr = QLabel(header_title)
    hdr.setObjectName("SectionHeader")
    hdr.setContentsMargins(4, 0, 0, 0)
    vbox.addWidget(hdr)

    card = QFrame()
    card.setObjectName("SettingsGroupCard")
    card_layout = QVBoxLayout(card)
    card_layout.setContentsMargins(0, 0, 0, 0)
    card_layout.setSpacing(0)
    for row in rows:
        card_layout.addWidget(row)
    vbox.addWidget(card)
    return wrapper


class SettingsDialog(ThemedDialog):
    """Categorized Apple-styled settings dialog with live theme preview and explicit Apply."""

    def __init__(
        self,
        settings: AppSettings,
        parent: QWidget | None = None,
        accent_hex: str | None = None,
        *,
        on_preview_theme: Callable[..., None] | None = None,
        on_check_updates: Callable[..., None] | None = None,
    ) -> None:
        is_dark = resolve_is_dark(settings.theme_mode, preset=settings.theme_preset)
        base_preset_pal = resolve_theme_palette(is_dark=is_dark, preset=settings.theme_preset)
        eff_accent = (
            accent_hex
            if (settings.adaptive_accent and accent_hex)
            else resolve_effective_accent(is_dark=is_dark, preset=settings.theme_preset, accent_color=settings.accent_color)
        )
        pal = resolve_theme_palette(
            is_dark=is_dark,
            preset=settings.theme_preset,
            accent_hex=eff_accent,
        )
        super().__init__(pal, parent)
        self.setWindowTitle("設定")
        self.setMinimumSize(860, 620)
        self._base_settings = settings
        self._accent_hex = accent_hex
        self._preview_cb = on_preview_theme
        self._check_updates_cb = on_check_updates
        self._pal = pal

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        # Left navigation rail
        sidebar = QFrame()
        sidebar.setObjectName("SettingsSidebar")
        sidebar.setFixedWidth(208)
        side_vbox = QVBoxLayout(sidebar)
        side_vbox.setContentsMargins(12, 16, 12, 16)
        side_vbox.setSpacing(8)

        self.search_settings_edit = QLineEdit()
        self.search_settings_edit.setFixedHeight(32)
        self.search_settings_edit.setPlaceholderText("搜尋設定")
        self.search_settings_edit.setAccessibleName("搜尋設定項目")
        self.search_settings_edit.setClearButtonEnabled(True)
        self.search_settings_edit.textChanged.connect(self._filter_settings)
        side_vbox.addWidget(self.search_settings_edit)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.nav_buttons: list[QPushButton] = []
        self._nav_icon_names: list[str] = []

        self.page_stack = QStackedWidget()
        self._searchable_rows: list[tuple[int, str, QFrame]] = []
        self._group_cards: list[tuple[QWidget, list[QFrame]]] = []
        self._switches: list[ToggleSwitch] = []

        # --- Build controls (preserving public attribute names for tests) ---
        out_wrap = QWidget()
        out_wrap.setObjectName("TransparentWrap")
        out_row = QHBoxLayout(out_wrap)
        out_row.setContentsMargins(0, 0, 0, 0)
        out_row.setSpacing(8)
        self.output_dir_edit = QLineEdit(settings.output_dir)
        self.output_dir_edit.setMinimumWidth(260)
        self.output_dir_edit.setAccessibleName("輸出資料夾路徑")
        browse_btn = QPushButton("瀏覽...")
        browse_btn.setAccessibleName("瀏覽輸出資料夾")
        browse_btn.clicked.connect(self._browse_output_dir)
        out_row.addWidget(self.output_dir_edit)
        out_row.addWidget(browse_btn)

        self.local_overwrite_cb = ToggleSwitch()
        self.local_overwrite_cb.setAccessibleName("本地補全直接覆寫原檔")
        self.local_overwrite_cb.setChecked(settings.local_overwrite_in_place)
        self._switches.append(self.local_overwrite_cb)

        self.conflict_policy_combo = SafeComboBox()
        self.conflict_policy_combo.setFixedWidth(240)
        self.conflict_policy_combo.setAccessibleName("同名檔案處理方式")
        for pol in FileConflictPolicy:
            self.conflict_policy_combo.addItem(pol.label, pol)
        pol_idx = self.conflict_policy_combo.findData(settings.file_conflict_policy)
        if pol_idx >= 0:
            self.conflict_policy_combo.setCurrentIndex(pol_idx)

        self.close_behavior_combo = SafeComboBox()
        self.close_behavior_combo.setFixedWidth(240)
        self.close_behavior_combo.setAccessibleName("關閉視窗行為")
        for cb in CloseBehavior:
            self.close_behavior_combo.addItem(cb.label, cb)
        effective_cb = settings.close_behavior
        if effective_cb == CloseBehavior.ASK and settings.minimize_to_tray:
            effective_cb = CloseBehavior.MINIMIZE_TO_TRAY
        cb_idx = self.close_behavior_combo.findData(effective_cb)
        if cb_idx >= 0:
            self.close_behavior_combo.setCurrentIndex(cb_idx)

        self.notify_on_complete_cb = ToggleSwitch()
        self.notify_on_complete_cb.setAccessibleName("下載完成時顯示系統匣通知")
        self.notify_on_complete_cb.setChecked(settings.notify_on_complete)
        self._switches.append(self.notify_on_complete_cb)

        self.auto_open_output_cb = ToggleSwitch()
        self.auto_open_output_cb.setAccessibleName("完成輸出後自動開啟資料夾")
        self.auto_open_output_cb.setChecked(settings.auto_open_output_on_complete)
        self._switches.append(self.auto_open_output_cb)

        tmpl_wrap = QWidget()
        tmpl_wrap.setObjectName("TransparentWrap")
        tmpl_col = QVBoxLayout(tmpl_wrap)
        tmpl_col.setContentsMargins(0, 0, 0, 0)
        tmpl_col.setSpacing(4)
        self.filename_template_combo = SafeComboBox()
        self.filename_template_combo.setEditable(True)
        self.filename_template_combo.setMinimumWidth(260)
        self.filename_template_combo.setAccessibleName("輸出檔名範本")
        for pat, _lbl in FILENAME_TEMPLATE_PRESETS:
            self.filename_template_combo.addItem(pat, pat)
        self.filename_template_combo.setEditText(settings.filename_template)
        self.filename_preview_label = QLabel("")
        self.filename_preview_label.setObjectName("SettingDesc")
        self.filename_template_combo.editTextChanged.connect(self._update_filename_preview)
        tmpl_col.addWidget(self.filename_template_combo)
        tmpl_col.addWidget(self.filename_preview_label)
        self._update_filename_preview(settings.filename_template)

        self._gd_custom_sources: list[str] = list(settings.gd_custom_sources)

        gd_src_wrap = QWidget()
        gd_src_wrap.setObjectName("TransparentWrap")
        gd_src_col = QVBoxLayout(gd_src_wrap)
        gd_src_col.setContentsMargins(0, 0, 0, 0)
        gd_src_col.setSpacing(4)
        gd_src_row = QHBoxLayout()
        gd_src_row.setContentsMargins(0, 0, 0, 0)
        gd_src_row.setSpacing(8)
        self.gd_source_mode_combo = SafeComboBox()
        self.gd_source_mode_combo.setMinimumWidth(190)
        self.gd_source_mode_combo.setAccessibleName("預設 GD 搜尋音源")
        self.gd_source_mode_combo.addItem("雙源擇優 (JOOX + 網易雲)", "auto")
        self.gd_source_mode_combo.addItem("僅 JOOX", "joox")
        self.gd_source_mode_combo.addItem("僅網易雲", "netease")
        self.gd_source_mode_combo.addItem("自訂音源", "custom")
        src_mode = settings.gd_source_mode if settings.gd_source_mode in ("auto", "joox", "netease", "custom") else "custom"
        if settings.gd_source_mode not in ("auto", "joox", "netease", "custom"):
            self._gd_custom_sources = [settings.gd_source_mode]
        src_idx = self.gd_source_mode_combo.findData(src_mode)
        self.gd_source_mode_combo.setCurrentIndex(src_idx if src_idx >= 0 else 0)
        self.gd_source_mode_combo.currentIndexChanged.connect(self._sync_gd_custom_summary)

        self.gd_custom_sources_btn = QPushButton("自訂...")
        self.gd_custom_sources_btn.setAccessibleName("選擇自訂 GD 搜尋音源")
        self.gd_custom_sources_btn.clicked.connect(self._open_gd_custom_dialog)
        gd_src_row.addWidget(self.gd_source_mode_combo)
        gd_src_row.addWidget(self.gd_custom_sources_btn)
        self.gd_custom_sources_label = QLabel("")
        self.gd_custom_sources_label.setObjectName("SettingDesc")
        gd_src_col.addLayout(gd_src_row)
        gd_src_col.addWidget(self.gd_custom_sources_label)

        self.gd_quality_combo = SafeComboBox()
        self.gd_quality_combo.setFixedWidth(240)
        self.gd_quality_combo.setAccessibleName("GD 目標音質")
        for br_val, full_lbl, _short_lbl in GD_QUALITY_OPTIONS:
            self.gd_quality_combo.addItem(full_lbl, br_val)
        q_idx = self.gd_quality_combo.findData(settings.gd_audio_br)
        self.gd_quality_combo.setCurrentIndex(q_idx if q_idx >= 0 else 0)
        self.gd_quality_combo.currentIndexChanged.connect(self._on_gd_quality_changed)

        self.strict_24bit_cb = ToggleSwitch()
        self.strict_24bit_cb.setAccessibleName("僅限下載 24-bit 無損 FLAC")
        self.strict_24bit_cb.setChecked(settings.effective_strict_24bit)
        self.strict_24bit_cb.toggled.connect(self._on_strict_24bit_toggled)
        self._switches.append(self.strict_24bit_cb)

        self.gd_probe_mode_combo = SafeComboBox()
        self.gd_probe_mode_combo.setFixedWidth(240)
        self.gd_probe_mode_combo.setAccessibleName("GD 音質探測策略")
        for mode_id, mode_lbl in GD_PROBE_MODES:
            self.gd_probe_mode_combo.addItem(mode_lbl, mode_id)
        pm_idx = self.gd_probe_mode_combo.findData(settings.gd_probe_mode)
        self.gd_probe_mode_combo.setCurrentIndex(pm_idx if pm_idx >= 0 else 0)
        self._sync_gd_custom_summary()

        self.interval_spin = SafeDoubleSpinBox()
        self.interval_spin.setMinimumWidth(120)
        self.interval_spin.setAccessibleName("GD API 最小請求間隔")
        self.interval_spin.setRange(0.5, 5.0)
        self.interval_spin.setSingleStep(0.1)
        self.interval_spin.setDecimals(1)
        self.interval_spin.setSuffix(" 秒")
        self.interval_spin.setValue(settings.gd_min_interval_sec)

        self.lyrics_style_combo = SafeComboBox()
        self.lyrics_style_combo.setAccessibleName("歌詞格式與相容度")
        self.lyrics_style_combo.setMinimumWidth(290)
        self.lyrics_style_combo.view().setTextElideMode(Qt.TextElideMode.ElideNone)
        for style in LyricsStyle:
            self.lyrics_style_combo.addItem(style.label, style)
        idx = self.lyrics_style_combo.findData(settings.lyrics_style)
        if idx >= 0:
            self.lyrics_style_combo.setCurrentIndex(idx)
        self.lyrics_style_combo.currentIndexChanged.connect(self._sync_ms_digits_enabled)

        self.ms_digits_combo = SafeComboBox()
        self.ms_digits_combo.setFixedWidth(240)
        self.ms_digits_combo.setAccessibleName("歌詞毫秒位數")
        self.ms_digits_combo.addItem("3 位數 (mm:ss.xxx)", 3)
        self.ms_digits_combo.addItem("2 位數 (mm:ss.xx)", 2)
        ms_idx = self.ms_digits_combo.findData(settings.lrc_ms_digits)
        if ms_idx >= 0:
            self.ms_digits_combo.setCurrentIndex(ms_idx)
        self._sync_ms_digits_enabled()

        self.preserve_cover_cb = ToggleSwitch()
        self.preserve_cover_cb.setAccessibleName("保留封面原圖不壓縮")
        self.preserve_cover_cb.setChecked(settings.preserve_original_cover)
        self._switches.append(self.preserve_cover_cb)

        self.export_sidecar_lrc_cb = ToggleSwitch()
        self.export_sidecar_lrc_cb.setAccessibleName("輸出時同步產生同名 .lrc 歌詞檔")
        self.export_sidecar_lrc_cb.setChecked(settings.export_sidecar_lrc)
        self._switches.append(self.export_sidecar_lrc_cb)

        self.include_translation_cb = ToggleSwitch()
        self.include_translation_cb.setAccessibleName("包含雙語與翻譯歌詞")
        self.include_translation_cb.setChecked(settings.include_translation_lyrics)
        self._switches.append(self.include_translation_cb)

        self.theme_combo = SafeComboBox()
        self.theme_combo.setFixedWidth(240)
        self.theme_combo.setAccessibleName("外觀主題")
        for tid, label, _m, _p in UNIFIED_THEME_OPTIONS:
            self.theme_combo.addItem(label, tid)
        active_tid = theme_id_from_settings(settings.theme_mode, settings.theme_preset)
        theme_idx = self.theme_combo.findData(active_tid)
        if theme_idx >= 0:
            self.theme_combo.setCurrentIndex(theme_idx)

        self.accent_swatch_row = AccentSwatchRow(
            initial_color=settings.accent_color,
            preset_default=base_preset_pal.accent,
            is_dark=is_dark,
        )

        self.adaptive_accent_cb = ToggleSwitch()
        self.adaptive_accent_cb.setAccessibleName("依封面主色動態調整點綴色")
        self.adaptive_accent_cb.setChecked(settings.adaptive_accent)
        self._switches.append(self.adaptive_accent_cb)

        self.font_size_combo = SafeComboBox()
        self.font_size_combo.setFixedWidth(240)
        self.font_size_combo.setAccessibleName("介面字級")
        self.font_size_combo.addItem("標準（12px）", 12)
        self.font_size_combo.addItem("舒適（14px）", 14)
        fs_idx = self.font_size_combo.findData(14 if settings.ui_font_size == 14 else 12)
        if fs_idx >= 0:
            self.font_size_combo.setCurrentIndex(fs_idx)

        self.github_repo_edit = QLineEdit(settings.github_repo)
        self.github_repo_edit.setFixedWidth(240)
        self.github_repo_edit.setPlaceholderText(DEFAULT_GITHUB_REPO)
        self.github_repo_edit.setAccessibleName("GitHub 更新來源儲存庫")

        self.check_update_startup_cb = ToggleSwitch()
        self.check_update_startup_cb.setAccessibleName("啟動時自動檢查更新")
        self.check_update_startup_cb.setChecked(settings.check_update_on_startup)
        self._switches.append(self.check_update_startup_cb)

        for sw in self._switches:
            sw.set_theme_colors(accent_hex=pal.accent, is_dark=pal.is_dark)

        # --- Build Pages ---
        p0_r1 = _build_setting_row("預設輸出資料夾", out_wrap)
        p0_r2 = _build_setting_row(
            "輸出檔名範本",
            tmpl_wrap,
            description="{artist} {title} {album} {track} {year}",
        )
        p0_r3 = _build_setting_row(
            "本地補全直接覆寫原檔",
            self.local_overwrite_cb,
            description="關閉時另存至輸出資料夾",
        )
        p0_r4 = _build_setting_row("同名檔案處理策略", self.conflict_policy_combo, is_last=True)
        p0_r5 = _build_setting_row("關閉視窗", self.close_behavior_combo)
        p0_r6 = _build_setting_row("完成任務時通知提醒", self.notify_on_complete_cb)
        p0_r7 = _build_setting_row("完成後自動開啟輸出資料夾", self.auto_open_output_cb, is_last=True)
        self._add_category(
            0,
            "通用",
            "settings",
            pal.text,
            [
                (
                    "檔案與輸出",
                    [
                        (p0_r1, "輸出 資料夾 路徑 output"),
                        (p0_r2, "檔名 範本 命名 資料夾 artist title album track template"),
                        (p0_r3, "本地 覆寫 原檔"),
                        (p0_r4, "同名 檔案 衝突 覆寫 跳過 自動編號"),
                    ],
                ),
                (
                    "視窗與系統匣",
                    [
                        (p0_r5, "關閉 視窗 系統匣 托盤 最小化 退出 詢問 提示"),
                        (p0_r6, "通知 完成 提示"),
                        (p0_r7, "開啟 資料夾 完成 自動"),
                    ],
                ),
            ],
        )

        p1_r0 = _build_setting_row("預設搜尋音源", gd_src_wrap)
        p1_r_q = _build_setting_row("目標音質", self.gd_quality_combo)
        p1_r_probe = _build_setting_row("音質探測策略", self.gd_probe_mode_combo)
        p1_r1 = _build_setting_row("僅限下載 24-bit 無損 FLAC", self.strict_24bit_cb, is_last=True)
        p1_r2 = _build_setting_row("GD API 最小請求間隔", self.interval_spin, is_last=True)
        self._add_category(
            1,
            "下載與音質",
            "download",
            pal.text,
            [
                (
                    "GD 音源與音質",
                    [
                        (p1_r0, "GD 音源 來源 自訂 joox netease bilibili tencent kuwo tidal qobuz apple ytmusic spotify 網易雲 B站 QQ 酷我"),
                        (p1_r_q, "GD 音質 位元率 128 192 320 740 999 16-bit 24-bit 高品 無損"),
                        (p1_r_probe, "探測 策略 省額度 按需 全音源 自動 比對"),
                        (p1_r1, "24-bit 無損 FLAC 音質 限制 鎖定"),
                    ],
                ),
                ("連線節流", [(p1_r2, "GD API 請求 間隔 速率")]),
            ],
        )

        p2_r1 = _build_setting_row("預設歌詞格式", self.lyrics_style_combo)
        p2_r2 = _build_setting_row("時間戳毫秒精度", self.ms_digits_combo)
        p2_r_tr = _build_setting_row(
            "包含雙語／翻譯歌詞",
            self.include_translation_cb,
            description="來源支援時附帶譯文",
        )
        p2_r3 = _build_setting_row("同步產生同名 .lrc 歌詞檔", self.export_sidecar_lrc_cb, is_last=True)
        p2_r4 = _build_setting_row(
            "保留封面原圖不壓縮",
            self.preserve_cover_cb,
            description="超過 3.8 MB 可能影響部分播放器",
            is_last=True,
        )
        self._add_category(
            2,
            "歌詞與封面",
            "disc",
            pal.text,
            [
                (
                    "歌詞引擎",
                    [
                        (p2_r1, "歌詞 格式 相容度 逐字 逐行 純文字"),
                        (p2_r2, "毫秒 時間戳 精度"),
                        (p2_r_tr, "雙語 翻譯 譯文 原文 歌詞"),
                        (p2_r3, "lrc 側載 外掛 同步 輸出"),
                    ],
                ),
                ("專輯封面", [(p2_r4, "封面 原圖 壓縮 尺寸")]),
            ],
        )

        p3_r1 = _build_setting_row("主題", self.theme_combo)
        p3_r2 = _build_setting_row("主題色", self.accent_swatch_row)
        p3_r3 = _build_setting_row("依封面主色動態點綴", self.adaptive_accent_cb)
        p3_r4 = _build_setting_row("介面字級", self.font_size_combo, is_last=True)
        self._add_category(
            3,
            "外觀",
            "palette",
            pal.text,
            [
                (
                    "主題與視覺",
                    [
                        (p3_r1, "主題 淺色 深色 system light dark oled nord 外觀"),
                        (p3_r2, "主題色 點綴色 顏色 accent color default blue purple pink red orange green teal graphite 自訂"),
                        (p3_r3, "封面 主色 點綴色 動態"),
                        (p3_r4, "字級 字體 大小 標準 舒適"),
                    ],
                ),
            ],
        )

        shortcut_specs = [
            ("搜尋", "Ctrl + F"),
            ("收合側邊欄", "Ctrl + B"),
            ("輸出 / 執行", "Ctrl + Enter"),
            ("試聽 / 暫停", "Space"),
            ("倒轉 / 快轉 10 秒", "← / →"),
            ("切換分頁", "Ctrl + 1 / 2 / 3 / 4"),
            ("設定", "Ctrl + ,"),
        ]
        sc_rows = []
        for i, (action, keys) in enumerate(shortcut_specs):
            badge = QLabel(keys)
            badge.setObjectName("KeycapHint")
            sc_rows.append(_build_setting_row(action, badge, is_last=(i == len(shortcut_specs) - 1)))
        self._add_category(
            4,
            "快捷鍵",
            "keyboard",
            pal.text,
            [("鍵盤快捷鍵", [(r, f"{act} {k}") for r, (act, k) in zip(sc_rows, shortcut_specs)])],
        )

        icon_preview = QLabel()
        icon_preview.setFixedSize(40, 40)
        icon_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_file = resolve_app_icon_path()
        if icon_file is not None:
            pm = load_rounded_icon_pixmap(icon_file, size=40, radius=10)
            if not pm.isNull():
                icon_preview.setPixmap(pm)

        self.update_status_label = QLabel("")
        self.update_status_label.setObjectName("MutedLabel")
        self.update_status_label.setVisible(False)

        self.check_update_btn = QPushButton("檢查更新")
        self.check_update_btn.setAccessibleName("立即檢查軟體更新")
        self.check_update_btn.clicked.connect(self._handle_check_updates)

        p5_r2_ctrl = QWidget()
        p5_r2_ctrl.setObjectName("TransparentWrap")
        p5_r2_hbox = QHBoxLayout(p5_r2_ctrl)
        p5_r2_hbox.setContentsMargins(0, 0, 0, 0)
        p5_r2_hbox.setSpacing(8)
        p5_r2_hbox.addWidget(self.update_status_label)
        p5_r2_hbox.addWidget(self.check_update_btn)

        p5_r1 = _build_setting_row(f"Music Toolbox v{APP_VERSION}", icon_preview)
        p5_r2 = _build_setting_row("檢查最新版本", p5_r2_ctrl)
        p5_r3 = _build_setting_row("啟動時自動檢查更新", self.check_update_startup_cb)
        self.cache_status_label = QLabel("")
        self.cache_status_label.setObjectName("SettingDesc")
        self.cache_status_label.setVisible(False)

        self.clear_cache_btn = QPushButton("清理快取")
        self.clear_cache_btn.setAccessibleName("清理暫存與歌詞快取")
        self.clear_cache_btn.clicked.connect(self._handle_clear_cache)

        p5_cache_ctrl = QWidget()
        p5_cache_ctrl.setObjectName("TransparentWrap")
        p5_cache_hbox = QHBoxLayout(p5_cache_ctrl)
        p5_cache_hbox.setContentsMargins(0, 0, 0, 0)
        p5_cache_hbox.setSpacing(8)
        p5_cache_hbox.addWidget(self.cache_status_label)
        p5_cache_hbox.addWidget(self.clear_cache_btn)

        p5_r4 = _build_setting_row(
            "GitHub 更新來源",
            self.github_repo_edit,
            description="留空使用預設",
        )
        p5_r_cache = _build_setting_row(
            "清理暫存與快取",
            p5_cache_ctrl,
            description="不影響設定與音檔",
            is_last=False,
        )
        self.open_logs_btn = QPushButton("開啟日誌資料夾")
        self.open_logs_btn.setAccessibleName("開啟應用程式日誌資料夾")
        self.open_logs_btn.clicked.connect(self._handle_open_logs_dir)
        p5_r_logs = _build_setting_row("錯誤日誌", self.open_logs_btn, is_last=True)
        p5_r5 = _build_setting_row(
            "資料來源與授權",
            QLabel("GPL-3.0"),
            description="GD Studio API · LDDC · mutagen",
            is_last=True,
        )
        self._add_category(
            5,
            "關於",
            "info",
            pal.text,
            [
                (
                    "應用程式與更新",
                    [
                        (p5_r1, "版本 Music Toolbox about 關於"),
                        (p5_r2, "更新 update 檢查 下載 版本"),
                        (p5_r3, "自動 檢查 更新 啟動"),
                        (p5_r4, "GitHub repo 儲存庫 更新"),
                        (p5_r_cache, "清理快取 清理暫存 清理 快取 暫存 cache 移除 空間"),
                        (p5_r_logs, "日誌 log logs 診斷 錯誤 排錯 資料夾"),
                    ],
                ),
                (
                    "授權資訊",
                    [
                        (p5_r5, "授權 GPL-3.0 LDDC GD音樂台 MusicTag"),
                    ],
                ),
            ],
        )

        for btn in self.nav_buttons:
            side_vbox.addWidget(btn)
        side_vbox.addStretch(1)

        if self.nav_buttons:
            self.nav_buttons[0].setChecked(True)
            self.page_stack.setCurrentIndex(0)

        body.addWidget(sidebar)
        body.addWidget(self.page_stack, 1)
        outer.addLayout(body, 1)

        # Bottom dialog footer with unified order: [取消] on left, primary [儲存設定] on right
        footer = QFrame()
        footer.setObjectName("StatusBar")
        f_row = QHBoxLayout(footer)
        f_row.setContentsMargins(16, 12, 16, 12)
        f_row.setSpacing(8)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.save_btn = QPushButton("儲存設定")
        self.save_btn.setObjectName("PrimaryButton")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self.accept)
        f_row.addStretch(1)
        f_row.addWidget(self.cancel_btn)
        f_row.addWidget(self.save_btn)
        outer.addWidget(footer)

        self._connect_change_signals()

    def _connect_change_signals(self) -> None:
        self.theme_combo.currentIndexChanged.connect(self._on_appearance_changed)
        self.accent_swatch_row.color_changed.connect(self._on_accent_swatch_changed)
        self.adaptive_accent_cb.toggled.connect(self._on_appearance_changed)
        self.font_size_combo.currentIndexChanged.connect(self._on_appearance_changed)

    def _update_filename_preview(self, tmpl: str) -> None:
        rel = format_output_relative_path(
            tmpl,
            title="群青",
            artist="YOASOBI",
            album="THE BOOK",
            track_number="1",
            year="2021",
            ext=".flac",
        )
        self.filename_preview_label.setText(f"範例：{rel.as_posix()}")

    def _handle_check_updates(self) -> None:
        if self._check_updates_cb is None:
            return
        repo = self.github_repo_edit.text().strip()
        param_count = len(inspect.signature(self._check_updates_cb).parameters)

        def _on_done(status_text: str) -> None:
            try:
                self.check_update_btn.setEnabled(True)
                self.check_update_btn.setText("檢查更新")
                if status_text:
                    self.update_status_label.setText(status_text)
                    self.update_status_label.setVisible(True)
            except RuntimeError:
                pass

        self.check_update_btn.setEnabled(False)
        self.check_update_btn.setText("檢查中...")
        if param_count >= 2:
            self._check_updates_cb(repo, _on_done)
        else:
            self._check_updates_cb(repo)
            _on_done("")

    def _handle_clear_cache(self) -> None:
        removed, freed = clear_app_caches(include_lddc=True)
        _qss_icon_url.cache_clear()
        if removed > 0 or freed > 0:
            msg = f"已清理 {removed} 項（釋放 {format_bytes(freed)}）" if freed > 0 else f"已清理 {removed} 項"
        else:
            msg = "目前無待清理快取"
        self.cache_status_label.setText(msg)
        self.cache_status_label.setVisible(True)

    def _handle_open_logs_dir(self) -> None:
        log_dir = get_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir)))

    def _on_accent_swatch_changed(self, hex_color: str) -> None:
        if hex_color and self.adaptive_accent_cb.isChecked():
            blocked = self.adaptive_accent_cb.blockSignals(True)
            try:
                self.adaptive_accent_cb.setChecked(False)
            finally:
                self.adaptive_accent_cb.blockSignals(blocked)
        self._on_appearance_changed()

    def _on_appearance_changed(self) -> None:
        theme_id = str(self.theme_combo.currentData() or "system")
        mode, preset = settings_from_theme_id(theme_id)
        adaptive = self.adaptive_accent_cb.isChecked()
        accent_color = self.accent_swatch_row.current_color()
        font_size = int(self.font_size_combo.currentData() or 12)
        is_dark = resolve_is_dark(mode, preset=preset)
        base_preset_pal = resolve_theme_palette(is_dark=is_dark, preset=preset)
        self.accent_swatch_row.set_preset_default(base_preset_pal.accent, is_dark=is_dark)
        eff_accent = (
            self._accent_hex
            if (adaptive and self._accent_hex)
            else resolve_effective_accent(is_dark=is_dark, preset=preset, accent_color=accent_color)
        )
        pal = resolve_theme_palette(
            is_dark=is_dark,
            preset=preset,
            accent_hex=eff_accent,
        )
        self._pal = pal
        self.apply_titlebar_theme(pal)
        for sw in self._switches:
            sw.set_theme_colors(accent_hex=pal.accent, is_dark=pal.is_dark)
        self._refresh_nav_icons()
        self._base_settings = replace(
            self._base_settings,
            theme_mode=mode,
            theme_preset=preset,
            adaptive_accent=adaptive,
            accent_color=accent_color,
            ui_font_size=font_size,
        )
        if self._preview_cb is not None:
            param_count = len(inspect.signature(self._preview_cb).parameters)
            if param_count >= 5:
                self._preview_cb(mode, preset, adaptive, accent_color, font_size)
            elif param_count == 4:
                self._preview_cb(mode, preset, adaptive, accent_color)
            else:
                self._preview_cb(mode, preset, adaptive)

    def _add_category(
        self,
        index: int,
        title: str,
        icon_name: str,
        icon_color: str,
        groups: list[tuple[str, list[tuple[QFrame, str]]]],
    ) -> None:
        nav_btn = QPushButton(f" {title}")
        nav_btn.setObjectName("SettingsNavBtn")
        nav_btn.setFixedHeight(36)
        nav_btn.setCheckable(True)
        nav_btn.setIcon(make_icon(icon_name, icon_color, size=16))
        nav_btn.clicked.connect(lambda _checked=False, idx=index: self.select_category(idx))
        self.nav_group.addButton(nav_btn, index)
        self.nav_buttons.append(nav_btn)
        self._nav_icon_names.append(icon_name)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        container = QWidget()
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(24, 20, 24, 20)
        vbox.setSpacing(16)

        head_title = QLabel(title)
        head_title.setStyleSheet("font-size: 20px; font-weight: 700;")
        vbox.addWidget(head_title)

        for grp_title, row_pairs in groups:
            row_widgets = [rw for rw, _ in row_pairs]
            card_wrap = _build_group_card(grp_title, row_widgets)
            vbox.addWidget(card_wrap)
            self._group_cards.append((card_wrap, row_widgets))
            for rw, kw in row_pairs:
                self._searchable_rows.append((index, f"{title} {grp_title} {kw}".lower(), rw))

        vbox.addStretch(1)
        scroll.setWidget(container)
        self.page_stack.addWidget(scroll)

    def _refresh_nav_icons(self) -> None:
        for btn, icon_name in zip(self.nav_buttons, self._nav_icon_names):
            col = self._pal.accent if btn.isChecked() else self._pal.muted
            btn.setIcon(make_icon(icon_name, col, size=16))

    def select_category(self, index: int) -> None:
        if 0 <= index < len(self.nav_buttons):
            self.nav_buttons[index].setChecked(True)
            self.page_stack.setCurrentIndex(index)
            self._refresh_nav_icons()

    def _filter_settings(self, query: str) -> None:
        q = query.strip().lower()
        if not q:
            for _, _, row in self._searchable_rows:
                row.setVisible(True)
            for card_wrap, _ in self._group_cards:
                card_wrap.setVisible(True)
            for btn in self.nav_buttons:
                btn.setVisible(True)
            return

        matched_pages: set[int] = set()
        matched_rows: set[QFrame] = set()
        for page_idx, keywords, row in self._searchable_rows:
            hit = q in keywords
            row.setVisible(hit)
            if hit:
                matched_pages.add(page_idx)
                matched_rows.add(row)

        for card_wrap, rows in self._group_cards:
            card_wrap.setVisible(any(r in matched_rows for r in rows))

        for idx, btn in enumerate(self.nav_buttons):
            btn.setVisible(idx in matched_pages)

        if matched_pages and self.page_stack.currentIndex() not in matched_pages:
            self.select_category(min(matched_pages))

    def _sync_gd_custom_summary(self) -> None:
        mode = str(self.gd_source_mode_combo.currentData() or "auto")
        if mode == "custom":
            summary = format_gd_sources_summary(self._gd_custom_sources, compact=False)
            self.gd_custom_sources_label.setText(f"目前自訂：{summary}")
            self.gd_custom_sources_label.setVisible(True)
        else:
            self.gd_custom_sources_label.setText("")
            self.gd_custom_sources_label.setVisible(False)

    def _open_gd_custom_dialog(self) -> None:
        cur_br = int(self.gd_quality_combo.currentData() or 999)
        dlg = GDCustomSourceDialog(
            self._gd_custom_sources,
            cur_br,
            self._pal,
            parent=self,
        )
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._gd_custom_sources = dlg.selected_sources()
            custom_idx = self.gd_source_mode_combo.findData("custom")
            if custom_idx >= 0:
                self.gd_source_mode_combo.setCurrentIndex(custom_idx)
            q_idx = self.gd_quality_combo.findData(dlg.selected_br())
            if q_idx >= 0:
                self.gd_quality_combo.setCurrentIndex(q_idx)
            self._sync_gd_custom_summary()

    def _on_gd_quality_changed(self, _index: int) -> None:
        br = int(self.gd_quality_combo.currentData() or 999)
        if br != 999 and self.strict_24bit_cb.isChecked():
            self.strict_24bit_cb.blockSignals(True)
            self.strict_24bit_cb.setChecked(False)
            self.strict_24bit_cb.blockSignals(False)

    def _on_strict_24bit_toggled(self, checked: bool) -> None:
        if checked and int(self.gd_quality_combo.currentData() or 999) != 999:
            q_idx = self.gd_quality_combo.findData(999)
            if q_idx >= 0:
                self.gd_quality_combo.blockSignals(True)
                self.gd_quality_combo.setCurrentIndex(q_idx)
                self.gd_quality_combo.blockSignals(False)

    def _sync_ms_digits_enabled(self) -> None:
        style = self.lyrics_style_combo.currentData()
        self.ms_digits_combo.setEnabled(style != LyricsStyle.PLAIN_TEXT)

    def _browse_output_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "選擇輸出資料夾", self.output_dir_edit.text().strip())
        if chosen:
            self.output_dir_edit.setText(chosen)

    def result_settings(self) -> AppSettings:
        """Build updated AppSettings from current form inputs."""
        out_dir = self.output_dir_edit.text().strip() or self._base_settings.output_dir
        style = self.lyrics_style_combo.currentData() or LyricsStyle.ENHANCED_LRC
        ms_digits = int(self.ms_digits_combo.currentData() or 3)
        conflict = self.conflict_policy_combo.currentData() or FileConflictPolicy.OVERWRITE
        close_behavior = self.close_behavior_combo.currentData() or CloseBehavior.ASK
        theme_id = str(self.theme_combo.currentData() or "system")
        mode, preset = settings_from_theme_id(theme_id)
        tmpl = self.filename_template_combo.currentText().strip() or "{artist} - {title}"
        gd_source_mode = str(self.gd_source_mode_combo.currentData() or "auto")
        gd_audio_br = int(self.gd_quality_combo.currentData() or 999)
        gd_probe_mode = str(self.gd_probe_mode_combo.currentData() or "smart")
        strict_24bit = self.strict_24bit_cb.isChecked() and gd_audio_br == 999
        return replace(
            self._base_settings,
            output_dir=out_dir,
            strict_24bit_only=strict_24bit,
            gd_source_mode=gd_source_mode,
            gd_custom_sources=list(self._gd_custom_sources),
            gd_audio_br=gd_audio_br,
            gd_probe_mode=gd_probe_mode,
            lyrics_style=style,
            lrc_ms_digits=ms_digits,
            include_translation_lyrics=self.include_translation_cb.isChecked(),
            gd_min_interval_sec=round(self.interval_spin.value(), 1),
            local_overwrite_in_place=self.local_overwrite_cb.isChecked(),
            preserve_original_cover=self.preserve_cover_cb.isChecked(),
            export_sidecar_lrc=self.export_sidecar_lrc_cb.isChecked(),
            filename_template=tmpl,
            auto_open_output_on_complete=self.auto_open_output_cb.isChecked(),
            theme_mode=mode,
            adaptive_accent=self.adaptive_accent_cb.isChecked(),
            theme_preset=preset,
            accent_color=self.accent_swatch_row.current_color(),
            ui_font_size=int(self.font_size_combo.currentData() or 12),
            file_conflict_policy=conflict,
            close_behavior=close_behavior,
            minimize_to_tray=(close_behavior == CloseBehavior.MINIMIZE_TO_TRAY),
            notify_on_complete=self.notify_on_complete_cb.isChecked(),
            github_repo=self.github_repo_edit.text().strip(),
            check_update_on_startup=self.check_update_startup_cb.isChecked(),
        )
