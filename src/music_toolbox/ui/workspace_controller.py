"""Workspace controller: mode switching, filtering, settings dialog, drag-and-drop, local load, and GD search."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QFontMetrics
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QTableWidgetItem

from ..audio_probe import parse_filename_query, read_local_audio_info
from ..config import save_settings
from ..duplicate_guard import build_local_search_query
from ..gd_import import load_gd_export_file
from ..lyrics_service import reset_lyric_source_health
from ..matcher import audio_quality_rank
from ..models import (
    AppSettings,
    AudioQualityInfo,
    CoverArt,
    GDTrack,
    LyricResult,
    LyricsStyle,
    TrackBundle,
    gd_quality_label,
    gd_source_label,
)
from ..pipeline import SUPPORTED_AUDIO_EXTS
from ..preview_cache import PreviewAudioCache
from ..tagger import extract_embedded_cover, load_cover_from_file
from .batch_controller import _batch_item_state
from .main_window_builders import SUPPORTED_IMAGE_EXTS
from .queue_controller import _queue_item_state
from .theme import extract_cover_accent
from .widgets import (
    ROLE_BADGE_COLOR,
    ROLE_BADGE_TEXT,
    ROLE_DIMMED,
    ROLE_ICON_COLOR,
    ROLE_ICON_NAME,
    ROLE_PRIMARY,
    ROLE_SUBTITLE,
    StyledMenu,
)


@dataclass
class _ModeWorkspaceState:
    """Isolated candidate list and inspector snapshot kept per workspace mode ('gd' vs 'local')."""

    candidates: list[GDTrack] = field(default_factory=list)
    searched: bool = False
    source_filter: str = "all"
    selected_row: int = -1
    bundle: TrackBundle | None = None
    cover: CoverArt | None = None
    cover_candidates: list[CoverArt] = field(default_factory=list)
    active_cover_idx: int = -1
    original_meta: dict[str, str] = field(default_factory=dict)
    title: str = ""
    artist: str = ""
    album: str = ""
    track_number: str = ""
    year: str = ""
    album_artist: str = ""
    lyrics: str = ""
    lyrics_cleared: bool = False
    lyric_candidates: list[LyricResult] = field(default_factory=list)
    active_lyric_idx: int = -1
    raw_lyric_offset_ms: int = 0
    quality_options: list[tuple[str, Any]] = field(default_factory=list)
    quality_current_idx: int = -1
    quality_text: str = "未選取歌曲"
    quality_tooltip: str = ""
    quality_state: str = "neutral"
    preview_source: str = ""
    preview_cache_key: str = ""
    preview_ext: str = ".flac"
    preview_duration: float = 0.0


class _WorkspaceMixin:
    """Mode coordination, filter bars, settings wiring, drag-and-drop, and search/candidate loading."""

    # --- Isolated Workspace Snapshots (GD Search vs Local Repair) ---

    def _clear_inspector_pane(self) -> None:
        """Reset right-side inspector controls cleanly without touching other modes' snapshots."""
        self._workers.cancel_background_probe()
        self._clear_probing_track_keys()
        self._suppress_editor_sync = True
        self._current_bundle = None
        self._original_meta = {}
        self.title_edit.setText("")
        self.artist_edit.setText("")
        self.album_edit.setText("")
        self.track_num_edit.setText("")
        self.year_edit.setText("")
        self.album_artist_edit.setText("")
        self.quality_badge.set_options([])
        self.quality_badge.setText("未選取歌曲")
        self.quality_badge.setToolTip("")
        self._set_widget_prop(self.quality_badge, "qualityState", "neutral")
        self._set_cover_candidates([], None)
        self._populate_lyric_candidates([], None)
        self._highlight_lyric_line(None)
        self._update_preview_source("")
        self._suppress_editor_sync = False
        self._lyrics_cleared = False
        self._sync_lyrics_action_buttons()
        self._refresh_tag_diff()
        self._update_export_enabled()

    def _snapshot_workspace_state(self, mode: str) -> None:
        if mode not in self._workspace_states:
            return
        st = self._workspace_states[mode]
        st.candidates = list(self._candidates)
        if mode == "gd":
            st.searched = self._gd_searched
        st.source_filter = self._source_filter
        st.selected_row = self.candidate_table.currentRow()
        st.bundle = self._current_bundle
        st.cover = self._current_cover
        st.cover_candidates = list(self._cover_candidates)
        st.active_cover_idx = self._active_cover_idx
        st.original_meta = dict(self._original_meta)
        st.title = self.title_edit.text()
        st.artist = self.artist_edit.text()
        st.album = self.album_edit.text()
        st.track_number = self.track_num_edit.text()
        st.year = self.year_edit.text()
        st.album_artist = self.album_artist_edit.text()
        st.lyrics = self.lyrics_edit.toPlainText()
        st.lyrics_cleared = bool(getattr(self, "_lyrics_cleared", False))
        st.lyric_candidates = [
            data
            for i in range(self.lyric_combo.count())
            if isinstance((data := self.lyric_combo.itemData(i)), LyricResult)
        ]
        st.active_lyric_idx = self.lyric_combo.currentIndex()
        st.raw_lyric_offset_ms = self._raw_lyric_offset_ms
        st.quality_options = [
            (self.quality_badge.option_text(i), self.quality_badge.option_data(i))
            for i in range(self.quality_badge.option_count())
        ]
        st.quality_current_idx = self.quality_badge.current_index()
        st.quality_text = self.quality_badge.text()
        st.quality_tooltip = self.quality_badge.toolTip()
        st.quality_state = str(self.quality_badge.property("qualityState") or "neutral")
        st.preview_source = self._preview_source
        st.preview_cache_key = self._preview_cache_key
        st.preview_ext = self._preview_ext
        st.preview_duration = self._preview_duration

    def _restore_workspace_state(self, mode: str) -> None:
        st = self._workspace_states[mode]
        self._source_filter = st.source_filter
        self.populate_candidates(st.candidates)
        if 0 <= st.selected_row < len(st.candidates):
            self._suppress_table_select = True
            self.candidate_table.selectRow(st.selected_row)
            self._suppress_table_select = False

        has_inspector = any(
            (
                st.bundle is not None,
                st.cover is not None,
                bool(st.title),
                bool(st.artist),
                bool(st.album),
                bool(st.lyrics),
                bool(st.preview_source),
            )
        )
        if not has_inspector:
            self._clear_inspector_pane()
            return

        self._suppress_editor_sync = True
        self._current_bundle = st.bundle
        self._original_meta = dict(st.original_meta) if mode == "local" else {}
        self.title_edit.setText(st.title)
        self.artist_edit.setText(st.artist)
        self.album_edit.setText(st.album)
        self.track_num_edit.setText(st.track_number)
        self.year_edit.setText(st.year)
        self.album_artist_edit.setText(st.album_artist)
        restored_cands = list(st.cover_candidates) if st.cover_candidates else ([st.cover] if st.cover is not None else [])
        self._set_cover_candidates(restored_cands, st.cover)

        self.quality_badge.set_options(st.quality_options, current_index=max(0, st.quality_current_idx))
        self.quality_badge.setText(st.quality_text)
        self.quality_badge.setToolTip(st.quality_tooltip)
        self._set_widget_prop(self.quality_badge, "qualityState", st.quality_state)

        selected_lyr = (
            st.lyric_candidates[st.active_lyric_idx]
            if 0 <= st.active_lyric_idx < len(st.lyric_candidates)
            else (st.lyric_candidates[0] if st.lyric_candidates else None)
        )
        self._populate_lyric_candidates(st.lyric_candidates, selected_lyr)
        self._lyrics_cleared = bool(st.lyrics_cleared)
        self._raw_lyric_offset_ms = st.raw_lyric_offset_ms
        if hasattr(self, "lyrics_view"):
            self.lyrics_view.set_lyrics(st.lyrics)
        else:
            self.lyrics_edit.setPlainText(st.lyrics)
        self._update_lyric_type_badge(None if self._lyrics_cleared else selected_lyr)
        self._sync_offset_controls()
        self._update_preview_source(
            st.preview_source,
            st.preview_duration or None,
            cache_key=st.preview_cache_key,
            ext=st.preview_ext or ".flac",
        )
        self._suppress_editor_sync = False
        self._sync_lyrics_action_buttons()
        self._refresh_tag_diff()
        self._update_export_enabled()

    # --- Mode Switching & Inline Filtering ---

    def set_mode(self, mode: str) -> None:
        self._hide_search_history_popup()
        prev_mode = self._mode
        if prev_mode == mode:
            self._sync_mode_ui()
            self._refresh_nav_icons(self._palette)
            return

        if prev_mode == "batch":
            self._sync_right_pane_to_active_batch_item()
        elif prev_mode in ("gd", "local"):
            self._snapshot_workspace_state(prev_mode)
        elif prev_mode == "queue":
            owner = self._inspector_owner_mode
            if owner == "batch":
                self._sync_right_pane_to_active_batch_item()
            elif owner in ("gd", "local"):
                self._snapshot_workspace_state(owner)

        self._mode = mode
        self.gd_mode_btn.setChecked(mode == "gd")
        self.local_mode_btn.setChecked(mode == "local")
        self.batch_mode_btn.setChecked(mode == "batch")
        self.queue_mode_btn.setChecked(mode == "queue")

        if mode == "queue":
            # Preserve the previous page's right inspector, playback, and background tasks untouched
            pass
        elif mode in ("gd", "local"):
            returning_same_owner = prev_mode == "queue" and self._inspector_owner_mode == mode
            self._inspector_owner_mode = mode
            if not returning_same_owner:
                self._restore_workspace_state(mode)
            else:
                st = self._workspace_states[mode]
                self._source_filter = st.source_filter
                self.populate_candidates(st.candidates)
                if 0 <= st.selected_row < len(st.candidates):
                    self._suppress_table_select = True
                    self.candidate_table.selectRow(st.selected_row)
                    self._suppress_table_select = False
        elif mode == "batch":
            returning_same_owner = prev_mode == "queue" and self._inspector_owner_mode == "batch"
            self._inspector_owner_mode = "batch"
            if not returning_same_owner:
                if self._active_batch_idx is not None and 0 <= self._active_batch_idx < len(self._batch_items):
                    self._apply_batch_item_to_right_pane(self._batch_items[self._active_batch_idx])
                else:
                    self._clear_inspector_pane()

        self._sync_mode_ui()
        self._refresh_nav_icons(self._palette)

    def _sync_mode_ui(self) -> None:
        show_inspector = not self._inspector_hidden_by_user
        eff_insp = self._effective_inspector_mode()

        if self._mode == "gd":
            self.mode_stack.setCurrentIndex(0)
            self.left_table_stack.setCurrentIndex(0)
            if hasattr(self, "search_mode_bar"):
                self.search_mode_bar.setVisible(True)
            if self.candidate_table.isColumnHidden(3):
                self.candidate_table.setColumnHidden(3, False)
                self._cand_col_layout.refit()
            self.export_btn.setText("下載輸出")
            if self._gd_last_error and not self._candidates:
                self.cand_table_wrap.set_content(
                    "GD 搜尋暫時無法連線",
                    f"{self._gd_last_error}\n本地補全與歌詞來源不受影響",
                    "refresh",
                    cta_text="重試搜尋",
                    on_cta=self._retry_gd_search,
                )
            elif self._gd_searched and not self._candidates:
                self.cand_table_wrap.set_content(
                    "查無相符歌曲",
                    "調整上方關鍵字或切換音源",
                    "search",
                    cta_text="重試搜尋",
                    on_cta=self._retry_gd_search,
                )
            else:
                sub_mode = self.search_mode_bar.current_mode if hasattr(self, "search_mode_bar") else "track"
                empty_copy = {
                    "track": ("搜尋歌曲", "於上方輸入歌名或歌手"),
                    "album": ("搜尋專輯", "於上方輸入專輯名稱展開完整曲目"),
                    "playlist": ("解析歌單", "於上方貼上網易雲歌單連結或 ID，或拖放 JSON"),
                }
                etitle, esub = empty_copy.get(sub_mode, ("搜尋歌曲", "於上方輸入歌名或歌手"))
                self.cand_table_wrap.set_content(etitle, esub, "search")
            if hasattr(self, "gd_retry_btn"):
                has_gd_q = bool(self.search_input.text().strip()) or self._last_gd_search is not None
                self.gd_retry_btn.setEnabled(not self._workers.is_foreground_busy() and has_gd_q)
        elif self._mode == "local":
            self.mode_stack.setCurrentIndex(1)
            self.left_table_stack.setCurrentIndex(0)
            if hasattr(self, "search_mode_bar"):
                self.search_mode_bar.setVisible(False)
            if not self.candidate_table.isColumnHidden(3):
                self.candidate_table.setColumnHidden(3, True)
                self._cand_col_layout.refit()
            self.local_file_label.setVisible(self._local_audio_path is not None)
            if hasattr(self, "local_retry_btn"):
                self.local_retry_btn.setEnabled(not self._workers.is_foreground_busy() and self._local_audio_path is not None)
            self.export_btn.setText("覆寫原檔" if self.settings.local_overwrite_in_place else "輸出檔案")
            if self._local_audio_path is not None:
                if self._local_last_error and not self._candidates:
                    self.cand_table_wrap.set_content(
                        "GD 匹配暫時無法連線",
                        f"{self._local_last_error}\n右側已改由其他來源載入歌詞，可直接編輯輸出",
                        "refresh",
                        cta_text="重試匹配",
                        on_cta=self._retry_local_match,
                    )
                elif self._workspace_states["local"].searched:
                    self.cand_table_wrap.set_content(
                        "查無相符歌曲",
                        "調整上方關鍵字重新搜尋，或直接編輯右側標籤與歌詞",
                        "music",
                        cta_text="重試匹配",
                        on_cta=self._retry_local_match,
                    )
                else:
                    self.cand_table_wrap.set_content("已載入本地音檔", "於上方輸入關鍵字搜尋匹配封面與歌詞", "music")
            else:
                self.cand_table_wrap.set_content(
                    "選擇或拖放音檔",
                    "支援 FLAC · MP3 · M4A · WAV · OGG · OPUS",
                    "music",
                    cta_text="選擇音檔",
                    on_cta=self._pick_local_file,
                )
        elif self._mode == "batch":
            self.mode_stack.setCurrentIndex(2)
            self.left_table_stack.setCurrentIndex(1)
            self._refresh_batch_action_buttons()
            if self._batch_folder is not None and not self._batch_items:
                self.batch_table_wrap.set_content(
                    "資料夾內無支援音檔",
                    "重新選擇資料夾或勾選「含子資料夾」",
                    "folder",
                    cta_text="選擇資料夾",
                    on_cta=self._pick_batch_folder,
                )
            else:
                self.batch_table_wrap.set_content(
                    "選擇或拖放資料夾",
                    "支援 FLAC · MP3 · M4A · WAV · OGG · OPUS",
                    "folder",
                    cta_text="選擇資料夾",
                    on_cta=self._pick_batch_folder,
                )
        else:
            self.mode_stack.setCurrentIndex(3)
            self.left_table_stack.setCurrentIndex(2)
            if eff_insp == "gd":
                self.export_btn.setText("下載輸出")
            elif eff_insp == "local":
                self.export_btn.setText("覆寫原檔" if self.settings.local_overwrite_in_place else "輸出檔案")
            elif eff_insp == "batch":
                checked = sum(1 for it in self._batch_items if it.checked)
                prefix = "批次覆寫" if self.settings.local_overwrite_in_place else "批次輸出"
                self.export_btn.setText(f"{prefix} ({checked})")

        self.view_toggle_btn.setVisible(True)
        self._animate_inspector_visibility(show_inspector)
        self._sync_progress_visibility()

        self.cand_table_wrap.set_icon_color(self._palette.muted)
        is_cand_loading = self._mode in ("gd", "local") and (self._searching_mode == self._mode)
        self.cand_table_wrap.set_empty(len(self._candidates) == 0)
        self.cand_table_wrap.set_loading(is_cand_loading)
        self.batch_table_wrap.set_empty(len(self._batch_items) == 0)
        self.queue_table_wrap.set_empty(len(self._gd_queue) == 0)
        self._refresh_gd_queue_bar()
        self._sync_copy_url_visibility()
        self._refresh_preview_transport_state()
        self._refresh_tag_diff()
        self._update_export_enabled()
        self._refresh_filter_bars()

    def _refresh_filter_bars(self) -> None:
        if self._mode in ("gd", "local"):
            has_cands = bool(self._candidates) and (self._searching_mode != self._mode)
            self.cand_filter_bar.setVisible(has_cands)
            if has_cands:
                src_counts: dict[str, int] = {}
                for t in self._candidates:
                    src_counts[t.source] = src_counts.get(t.source, 0) + 1
                specs: list[tuple[str, str, int]] = [("all", "全部", len(self._candidates))]
                if len(src_counts) > 1 or set(src_counts.keys()) <= {"joox", "netease"}:
                    ordered_sources: list[str] = []
                    for preferred in ("joox", "netease"):
                        if preferred in src_counts or set(src_counts.keys()) <= {"joox", "netease"}:
                            ordered_sources.append(preferred)
                    for sid in src_counts:
                        if sid not in ordered_sources:
                            ordered_sources.append(sid)
                    for sid in ordered_sources:
                        specs.append((sid, gd_source_label(sid), src_counts.get(sid, 0)))
                else:
                    for sid, cnt in src_counts.items():
                        specs.append((sid, gd_source_label(sid), cnt))
                specs.append(("clean", "原版", sum(1 for t in self._candidates if not t.is_variant_penalized)))
                specs.append(("variant", "Live / 改編", sum(1 for t in self._candidates if t.is_variant_penalized)))
                valid_keys = {k for k, _, _ in specs}
                if self._source_filter not in valid_keys:
                    self._source_filter = "all"
                self.cand_filter_bar.set_pills(specs, self._source_filter, self.apply_sidebar_filter)
        elif self._mode == "batch":
            has_items = bool(self._batch_items)
            self.batch_filter_bar.setVisible(has_items)
            if has_items:
                states = [_batch_item_state(it) for it in self._batch_items]
                specs = [
                    ("all", "全部", len(states)),
                    ("ready", "已備妥", states.count("ready")),
                    ("pending", "待處理", states.count("pending")),
                    ("done", "已完成", states.count("done")),
                    ("failed", "失敗", states.count("failed")),
                ]
                self.batch_filter_bar.set_pills(specs, self._batch_filter, self.apply_sidebar_filter)
        else:
            has_q = bool(self._gd_queue)
            self.queue_filter_bar.setVisible(has_q)
            if has_q:
                states = [_queue_item_state(it) for it in self._gd_queue]
                hires = sum(1 for it in self._gd_queue if self._is_hires_queue_item(it))
                flac = sum(
                    1
                    for it in self._gd_queue
                    if self._is_flac_queue_item(it) and not self._is_hires_queue_item(it)
                )
                raw_specs = [
                    ("all", "全部", len(self._gd_queue)),
                    ("hires", "24-bit", hires),
                    ("flac", "FLAC", flac),
                    ("active", "下載中", states.count("active") + states.count("paused")),
                    ("done", "已完成", states.count("done") + states.count("skipped")),
                    ("failed", "失敗", states.count("error")),
                    ("pending", "等待中", states.count("pending")),
                ]
                specs = [
                    (k, lbl, cnt)
                    for k, lbl, cnt in raw_specs
                    if k == "all" or cnt > 0 or k == self._queue_filter
                ]
                self.queue_filter_bar.set_pills(specs, self._queue_filter, self.apply_sidebar_filter)

    def apply_sidebar_filter(self, filter_key: str) -> None:
        """Filter the currently active table combining inline pill filter and search box text."""
        if self._mode in ("gd", "local"):
            self._source_filter = filter_key
            for row, t in enumerate(self._candidates):
                show = (
                    filter_key == "all"
                    or (filter_key == "clean" and not t.is_variant_penalized)
                    or (filter_key == "variant" and t.is_variant_penalized)
                    or (filter_key not in ("all", "clean", "variant") and t.source == filter_key)
                )
                self.candidate_table.setRowHidden(row, not show)
            self._refresh_preview_transport_state()
        elif self._mode == "batch":
            self._batch_filter = filter_key
            q = self.batch_filter_input.text().strip().lower()
            for row, it in enumerate(self._batch_items):
                cat_ok = filter_key == "all" or _batch_item_state(it) == filter_key
                text_ok = (not q) or (q in it.audio_path.name.lower()) or (q in self._batch_match_summary(it).lower())
                self.batch_table.setRowHidden(row, not (cat_ok and text_ok))
            self._refresh_preview_transport_state()
        else:
            self._queue_filter = filter_key
            q = self.queue_filter_input.text().strip().lower()
            for row, it in enumerate(self._gd_queue):
                st = _queue_item_state(it)
                cat_ok = (
                    filter_key == "all"
                    or (filter_key == "hires" and self._is_hires_queue_item(it))
                    or (filter_key == "flac" and self._is_flac_queue_item(it) and not self._is_hires_queue_item(it))
                    or (filter_key == "active" and st in ("active", "paused"))
                    or (filter_key == "done" and st in ("done", "skipped"))
                    or (filter_key == "failed" and st == "error")
                    or (filter_key == "pending" and st == "pending")
                )
                hay = f"{it.track.name} {it.track.artist_str} {it.track.source_label} {it.quality_text}".lower()
                self.queue_table.setRowHidden(row, not (cat_ok and ((not q) or (q in hay))))

    # --- Settings & Output Folder ---

    def _sync_style_combo_to_settings(self) -> None:
        self.lyric_style_combo.blockSignals(True)
        idx = self.lyric_style_combo.findData(self.settings.lyrics_style)
        if idx >= 0:
            self.lyric_style_combo.setCurrentIndex(idx)
        self.lyric_style_combo.blockSignals(False)

    def _update_output_label(self) -> None:
        out_str = str(self.settings.output_dir or "").strip()
        if not out_str:
            self.open_output_btn.setText("輸出")
            self.open_output_btn.setToolTip("開啟輸出目錄")
            return
        max_px = 236
        fm = QFontMetrics(self.open_output_btn.font())
        display_path = out_str
        if fm.horizontalAdvance(out_str) > max_px:
            p = Path(out_str)
            parts = p.parts
            if len(parts) >= 3:
                root = parts[0].rstrip("\\/")
                for tail in (
                    f"{parts[-2]}\\{parts[-1]}" if len(parts) >= 4 else "",
                    parts[-1],
                ):
                    if not tail:
                        continue
                    candidate = f"{root}\\…\\{tail}" if root else f"…\\{tail}"
                    if fm.horizontalAdvance(candidate) <= max_px:
                        display_path = candidate
                        break
                else:
                    display_path = fm.elidedText(out_str, Qt.TextElideMode.ElideMiddle, max_px)
            else:
                display_path = fm.elidedText(out_str, Qt.TextElideMode.ElideMiddle, max_px)
        self.open_output_btn.setText(display_path)
        self.open_output_btn.setToolTip(f"開啟輸出目錄 · {out_str}")

    def _commit_dialog_settings(self, updated: AppSettings, *, baseline: AppSettings | None = None) -> None:
        base = baseline if baseline is not None else self.settings
        old_style = base.lyrics_style
        old_digits = base.lrc_ms_digits
        old_include_tr = base.include_translation_lyrics
        old_out_dir = base.output_dir
        old_br = base.gd_audio_br
        old_probe_mode = base.gd_probe_mode
        old_theme = base.theme_mode
        old_preset = base.theme_preset
        old_accent = base.adaptive_accent
        old_accent_color = base.accent_color
        old_font_size = base.ui_font_size
        self.settings = updated
        self.pipeline.update_settings(self.settings)
        save_settings(self.settings, path=self._settings_path)
        self._update_output_label()
        self._sync_gd_source_and_quality_controls()
        self._sync_style_combo_to_settings()
        self._sync_mode_ui()
        self._sync_offset_controls()
        font_px = 14 if self.settings.ui_font_size == 14 else 12
        if (
            self.settings.theme_mode != old_theme
            or self.settings.theme_preset != old_preset
            or self.settings.adaptive_accent != old_accent
            or self.settings.accent_color != old_accent_color
            or self.settings.ui_font_size != old_font_size
            or self._last_theme_key != (self._is_dark, self.settings.theme_preset, self._current_accent, font_px)
        ):
            self._apply_theme()
        else:
            self._refresh_status_pills()
        if self.settings.gd_audio_br != old_br or self.settings.gd_probe_mode != old_probe_mode:
            self.pipeline.invalidate_bundle_cache()
        if self.settings.gd_audio_br != old_br:
            self._refresh_candidate_quality_column()
        if (
            (self.settings.gd_audio_br != old_br or self.settings.gd_probe_mode != old_probe_mode)
            and self._effective_inspector_mode() == "gd"
            and self._current_bundle is not None
            and not self._workers.is_foreground_busy()
        ):
            self._load_candidate_bundle(self._current_bundle.selected_track)
        elif self._current_bundle is not None:
            self._refresh_quality_badge(self._current_bundle)
        if self.settings.lyrics_style != old_style:
            self._apply_lyrics_style_transition(old_style)
        elif (
            self.settings.lrc_ms_digits != old_digits
            or self.settings.include_translation_lyrics != old_include_tr
        ):
            self._reformat_current_candidates()
        if self.settings.output_dir != old_out_dir:
            self._schedule_output_dir_refresh(force=True)
        self.toast.show_toast("已套用設定", level="success")

    def _sync_gd_source_and_quality_controls(self) -> None:
        """Keep top-toolbar GD source selector and quality selector synced with persisted settings."""
        if hasattr(self, "source_combo"):
            mode = self.settings.gd_source_mode
            target_mode = mode if mode in ("auto", "joox", "netease") else "auto"
            self.source_combo.blockSignals(True)
            idx = self.source_combo.findData(target_mode)
            self.source_combo.setCurrentIndex(idx if idx >= 0 else 0)
            sub_mode = (
                self.search_mode_bar.current_mode
                if hasattr(self, "search_mode_bar") and self._mode == "gd"
                else "track"
            )
            if sub_mode == "playlist":
                self.source_combo.setToolTip("佇列音源 · 歌單解析自網易雲")
            else:
                self.source_combo.setToolTip("選擇音源")
            self.source_combo.blockSignals(False)

        if hasattr(self, "gd_quality_combo"):
            self.gd_quality_combo.blockSignals(True)
            q_idx = self.gd_quality_combo.findData(self.settings.gd_audio_br)
            self.gd_quality_combo.setCurrentIndex(q_idx if q_idx >= 0 else 0)
            self.gd_quality_combo.blockSignals(False)

    def _on_gd_source_combo_activated(self, index: int) -> None:
        mode = str(self.source_combo.itemData(index) or "auto")
        if mode not in ("auto", "joox", "netease"):
            mode = "auto"
        if mode != self.settings.gd_source_mode:
            self._save_persisted_settings(gd_source_mode=mode)
            self.pipeline.update_settings(self.settings)
        self._sync_gd_source_and_quality_controls()

    def _on_gd_quality_combo_changed(self, index: int) -> None:
        br = int(self.gd_quality_combo.itemData(index) or 999)
        if br == self.settings.gd_audio_br:
            return
        updates: dict[str, Any] = {"gd_audio_br": br}
        if br != 999 and self.settings.strict_24bit_only:
            updates["strict_24bit_only"] = False
        self._save_persisted_settings(**updates)
        self.pipeline.update_settings(self.settings)
        self._refresh_status_pills()
        self._refresh_icons(self._palette)
        self._refresh_candidate_quality_column()
        if self._mode == "gd" and self._current_bundle is not None and not self._workers.is_foreground_busy():
            self._load_candidate_bundle(self._current_bundle.selected_track)
        elif self._current_bundle is not None:
            self._refresh_quality_badge(self._current_bundle)
        self.toast.show_toast(f"目標音質已切換為 {gd_quality_label(br, short=True)}")

    def _open_settings(self, _checked: bool = False, category_index: int = 0) -> None:
        from .settings_dialog import SettingsDialog

        saved_snapshot = self.settings
        cover_accent = (
            extract_cover_accent(self._current_cover.data, is_dark=self._is_dark)
            if self._current_cover is not None
            else None
        )
        dlg = SettingsDialog(
            saved_snapshot,
            parent=self,
            accent_hex=cover_accent,
            on_preview_theme=lambda m, p, a, c, fs: self.apply_theme_settings(
                theme_mode=m,
                theme_preset=p,
                adaptive_accent=a,
                accent_color=c,
                ui_font_size=fs,
                persist=False,
            ),
            on_check_updates=lambda repo, cb=None: self.check_for_updates_async(
                silent=False, repo_override=repo, on_status=cb
            ),
        )
        if 0 <= category_index < len(dlg.nav_buttons):
            dlg.select_category(category_index)
        if dlg.exec():
            self._commit_dialog_settings(dlg.result_settings(), baseline=saved_snapshot)
        elif self.settings != saved_snapshot:
            self.settings = saved_snapshot
            self.pipeline.update_settings(self.settings)
            self._apply_theme()

    def _open_output_dir(self) -> None:
        out_dir = Path(self.settings.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(out_dir)))

    # --- Drag & Drop / Local File Selection ---

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    p = Path(url.toLocalFile())
                    if p.is_dir():
                        event.acceptProposedAction()
                        self.drop_overlay.show_hint(
                            "放開以載入資料夾",
                            p.name,
                            icon_name="folder",
                            icon_color=self._palette.accent,
                        )
                        return
                    ext = p.suffix.lower()
                    if ext in SUPPORTED_IMAGE_EXTS:
                        if not self._has_selected_track_for_cover():
                            event.ignore()
                            return
                        event.acceptProposedAction()
                        self.drop_overlay.show_hint(
                            "放開以更換封面",
                            p.name,
                            icon_name="sparkles",
                            icon_color=self._palette.accent,
                        )
                        return
                    if ext in SUPPORTED_AUDIO_EXTS:
                        event.acceptProposedAction()
                        self.drop_overlay.show_hint(
                            "放開以載入音檔",
                            p.name,
                            icon_name="music",
                            icon_color=self._palette.accent,
                        )
                        return
                    if ext == ".json":
                        event.acceptProposedAction()
                        self.drop_overlay.show_hint(
                            "放開以匯入歌單 JSON",
                            p.name,
                            icon_name="queue",
                            icon_color=self._palette.accent,
                        )
                        return
        event.ignore()

    def dragLeaveEvent(self, event: Any) -> None:
        self.drop_overlay.hide_hint()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop_overlay.hide_hint()
        for url in event.mimeData().urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.is_dir():
                    self.load_batch_folder(p)
                    event.acceptProposedAction()
                    return
                ext = p.suffix.lower()
                if ext in SUPPORTED_IMAGE_EXTS and p.is_file():
                    self._apply_dropped_cover_file(p)
                    event.acceptProposedAction()
                    return
                if ext in SUPPORTED_AUDIO_EXTS and p.is_file():
                    self.load_local_file(p)
                    event.acceptProposedAction()
                    return
                if ext == ".json" and p.is_file():
                    self._import_gd_json_file(p)
                    event.acceptProposedAction()
                    return

    def _apply_dropped_cover_file(self, path: Path) -> None:
        if not self._has_selected_track_for_cover():
            self.toast.show_toast("請先選取歌曲再更換封面", level="info")
            return
        try:
            cover = load_cover_from_file(path)
            self._apply_custom_cover(cover)
            self._on_editor_field_changed()
            self.status_label.setText(f"已套用拖放封面：{path.name} ({cover.width}×{cover.height})")
            self.toast.show_toast(f"已套用封面：{path.name}", level="success")
        except Exception as exc:
            QMessageBox.warning(self, "讀取封面失敗", str(exc))

    def _pick_local_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "選擇本地音訊檔案",
            "",
            "音訊檔案 (*.flac *.mp3 *.m4a *.wav *.ogg *.opus);;所有檔案 (*.*)",
        )
        if chosen:
            self.load_local_file(Path(chosen))

    def load_local_file(self, path: Path) -> None:
        """Switch to local mode, inspect file specs, and trigger GD search from filename."""
        self.set_mode("local")
        self._local_audio_path = path
        self._local_last_error = ""
        self._workspace_states["local"].searched = False
        self._source_filter = "all"
        self.populate_candidates([])
        self._clear_inspector_pane()
        local_dur: float | None = None
        self._original_meta = {}
        try:
            q, meta = read_local_audio_info(path)
            local_dur = q.duration_sec
            self._original_meta = dict(meta)
            label_text = f"{path.name} ({q.quality_label()})"
            self.local_file_label.setText(label_text)
            self.local_file_label.setToolTip(f"{path}\n{q.quality_label()}")
            self._suppress_editor_sync = True
            if meta.get("title"):
                self.title_edit.setText(meta["title"])
            if meta.get("artist"):
                self.artist_edit.setText(meta["artist"])
            if meta.get("album"):
                self.album_edit.setText(meta["album"])
            self.track_num_edit.setText(meta.get("track_number", ""))
            self.year_edit.setText(meta.get("year", ""))
            self.album_artist_edit.setText(meta.get("album_artist", ""))
            self._suppress_editor_sync = False
        except Exception:
            self.local_file_label.setText(path.name)
            self.local_file_label.setToolTip(str(path))

        embedded_cover = extract_embedded_cover(path)
        if embedded_cover is not None:
            self._set_cover(embedded_cover)

        query, exp_artist, exp_title, _origin = build_local_search_query(
            path,
            self._original_meta,
            parse_filename_query,
        )
        self.local_search_input.setText(query)
        self.local_search_input.setCursorPosition(0)
        self._sync_lyrics_action_buttons()
        if not self.refetch_lyrics_btn.isEnabled() and self.settings.lyrics_style != LyricsStyle.NONE and exp_title:
            self.refetch_lyrics_btn.setEnabled(not getattr(self, "_foreground_busy", False))

        self._sync_mode_ui()
        self._update_preview_source(str(path), local_dur)
        if query:
            self._start_search(
                query,
                self.settings.gd_source_mode,
                expected_artist=exp_artist,
                expected_title=exp_title,
            )

    # --- Search & Candidate Loading ---

    def trigger_search(self) -> None:
        self._hide_search_history_popup()
        if self._mode == "local":
            if self._local_audio_path is None or not self._local_audio_path.is_file():
                self.toast.show_toast("請先選擇或拖放一個本地音檔", level="info")
                return
            kw = self.local_search_input.text().strip()
            if not kw:
                return
            self._record_search_history(kw)
            _, exp_artist, exp_title = parse_filename_query(self._local_audio_path)
            if exp_artist and exp_title and kw != f"{exp_artist} {exp_title}":
                exp_artist, exp_title = None, None
            self._start_search(
                kw,
                self.settings.gd_source_mode,
                expected_artist=exp_artist,
                expected_title=exp_title,
            )
        elif self._mode == "gd":
            kw = self.search_input.text().strip()
            if not kw:
                return
            self._record_search_history(kw)
            sub_mode = self.search_mode_bar.current_mode if hasattr(self, "search_mode_bar") else "track"
            src_mode = str(self.source_combo.currentData() or "auto")
            if sub_mode == "album":
                self._start_album_search(kw, src_mode)
            elif sub_mode == "playlist":
                self._start_playlist_fetch(kw)
            else:
                self._start_search(kw, src_mode)

    def _on_gd_search_mode_changed(self, mode: str) -> None:
        placeholders = {
            "track": "搜尋歌曲",
            "album": "搜尋專輯",
            "playlist": "貼上網易雲歌單連結或 ID",
        }
        self.search_input.setPlaceholderText(placeholders.get(mode, "搜尋歌曲"))
        self._sync_gd_source_and_quality_controls()
        if self._mode == "gd" and not self._candidates:
            self._sync_mode_ui()

    def _start_album_search(self, keyword: str, source_mode: str) -> None:
        self._searching_mode = "gd"
        self._gd_last_error = ""
        self._last_gd_search = ("album", keyword, source_mode)
        self.cand_filter_bar.setVisible(False)
        self.cand_table_wrap.set_loading(True)
        src = source_mode if source_mode in ("joox", "netease") else "netease"
        self._launch_worker(
            self.pipeline.gd_client.search_album,
            keyword,
            source=src,
            count=30,
            on_success=lambda tracks: self._on_search_finished(tracks, target_mode="gd"),
            on_error=lambda msg: self._on_search_failed(msg, target_mode="gd"),
            status_text=f"正在搜尋專輯「{keyword}」...",
            use_cancel_callback=True,
            suppress_error_dialog=True,
        )

    def _start_playlist_fetch(self, playlist_input: str) -> None:
        self._searching_mode = "gd"
        self._gd_last_error = ""
        self._last_gd_search = ("playlist", playlist_input, "netease")
        self.cand_filter_bar.setVisible(False)
        self.cand_table_wrap.set_loading(True)
        self._launch_worker(
            self.pipeline.gd_client.fetch_playlist,
            playlist_input,
            on_success=lambda tracks: self._on_search_finished(tracks, target_mode="gd"),
            on_error=lambda msg: self._on_search_failed(msg, target_mode="gd"),
            status_text=f"正在解析歌單「{playlist_input}」...",
            use_cancel_callback=True,
            suppress_error_dialog=True,
        )

    def _prompt_import_gd_json(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "匯入 GD 網頁版／Solara JSON",
            str(Path.home()),
            "JSON 檔案 (*.json);;所有檔案 (*.*)",
        )
        if chosen:
            self._import_gd_json_file(Path(chosen))

    def _import_gd_json_file(self, path: Path) -> None:
        try:
            tracks = load_gd_export_file(path)
        except Exception as exc:
            self.toast.show_toast(f"匯入失敗：{exc}", level="error")
            return
        if not tracks:
            self.toast.show_toast("JSON 中未找到可匯入的曲目", level="warning")
            return
        self.set_mode("gd")
        out_dir = Path(self.settings.output_dir)
        self._output_dir_index.refresh_sync(out_dir)
        dups = self._output_dir_index.lookup(
            tracks,
            output_dir=out_dir,
            queued_items=self._gd_queue,
        )
        disk_dups = sum(1 for reason in dups.values() if reason == "已擁有")
        self.populate_candidates(tracks)
        added = self._add_tracks_to_gd_queue(tracks, candidate_pool=tracks)
        if added > 0 and disk_dups > 0:
            self.toast.show_toast(
                f"已匯入 {added} 首至佇列（{disk_dups} 首已存在輸出目錄）",
                level="info",
            )

    def _on_search_aborted(self, target_mode: str | None = None) -> None:
        if target_mode is None or self._searching_mode == target_mode:
            self._searching_mode = None
        if self._mode in ("gd", "local"):
            self.cand_table_wrap.set_loading(False)
            self._refresh_filter_bars()

    def _on_search_failed(self, msg: str, *, target_mode: str = "gd") -> None:
        self._on_search_aborted(target_mode)
        if "已取消" in msg:
            return
        if target_mode == "gd":
            self._gd_last_error = msg
        elif target_mode == "local":
            self._local_last_error = msg
        self._sync_mode_ui()
        self.toast.show_toast(msg, level="warning", duration_ms=5000)

        # In local mode, never leave lyrics blank when GD fails: automatically fetch LDDC lyrics
        if (
            target_mode == "local"
            and self._local_audio_path is not None
            and self._local_audio_path.is_file()
        ):
            self._load_local_fallback_lyrics(reason="GD 暫時無法連線")

    def _load_local_fallback_lyrics(self, *, reason: str = "") -> None:
        if self._local_audio_path is None or not self._local_audio_path.is_file():
            return
        local_path = self._local_audio_path
        title = self.title_edit.text().strip()
        artists = [a.strip() for a in self.artist_edit.text().split("/") if a.strip()]
        album = self.album_edit.text().strip()
        self._launch_worker(
            self.pipeline.prepare_local_fallback_bundle,
            local_path,
            title=title,
            artists=artists,
            album=album,
            reason=reason,
            on_success=lambda b: self._on_bundle_ready_for_mode(b, "local"),
            status_text="GD 暫時無法連線，正在從其他來源載入歌詞...",
            use_status_callback=True,
            use_cancel_callback=True,
            suppress_error_dialog=True,
        )

    def _retry_gd_search(self) -> None:
        if self._workers.is_foreground_busy():
            return
        self.pipeline.invalidate_bundle_cache()
        if hasattr(self.pipeline.gd_client, "clear_retry_cooldowns"):
            self.pipeline.gd_client.clear_retry_cooldowns()
        elif hasattr(self.pipeline.gd_client, "reset_service_health"):
            self.pipeline.gd_client.reset_service_health()
        reset_lyric_source_health()
        self._gd_last_error = ""
        kw = self.search_input.text().strip()
        if not kw and self._last_gd_search is not None:
            sub_mode, last_kw, last_src = self._last_gd_search
            self.search_input.setText(last_kw)
            if hasattr(self, "search_mode_bar"):
                self.search_mode_bar.set_mode(sub_mode)
            if last_src:
                idx = self.source_combo.findData(last_src)
                if idx >= 0:
                    self.source_combo.setCurrentIndex(idx)
            kw = last_kw
        if not kw:
            self.toast.show_toast("請先輸入搜尋關鍵字", level="info")
            return
        self.set_mode("gd")
        self.trigger_search()

    def _retry_local_match(self) -> None:
        if self._workers.is_foreground_busy():
            return
        self.pipeline.invalidate_bundle_cache()
        if self._local_audio_path is None or not self._local_audio_path.is_file():
            self.toast.show_toast("請先選擇或拖放一個本地音檔", level="info")
            return
        if hasattr(self.pipeline.gd_client, "clear_retry_cooldowns"):
            self.pipeline.gd_client.clear_retry_cooldowns()
        elif hasattr(self.pipeline.gd_client, "reset_service_health"):
            self.pipeline.gd_client.reset_service_health()
        reset_lyric_source_health()
        self._local_last_error = ""
        self.set_mode("local")
        kw = self.local_search_input.text().strip()
        if not kw:
            query, _, _, _ = build_local_search_query(
                self._local_audio_path,
                self._original_meta,
                parse_filename_query,
            )
            if query:
                self.local_search_input.setText(query)
                kw = query
        if kw:
            self.trigger_search()
        else:
            self._load_local_fallback_lyrics(reason="依本地標籤載入")

    def _start_search(
        self,
        keyword: str,
        source_mode: str,
        expected_artist: str | None = None,
        expected_title: str | None = None,
    ) -> None:
        target_mode = self._mode if self._mode in ("gd", "local") else "gd"
        self._searching_mode = target_mode
        if target_mode == "gd":
            self._gd_last_error = ""
            self._last_gd_search = ("track", keyword, source_mode)
        else:
            self._local_last_error = ""
        if self._mode == target_mode:
            self.cand_filter_bar.setVisible(False)
            self.cand_table_wrap.set_loading(True)
        self._launch_worker(
            self.pipeline.search_gd,
            keyword,
            source_mode,
            expected_artist,
            expected_title,
            on_success=lambda tracks, m=target_mode: self._on_search_finished(tracks, target_mode=m),
            on_error=lambda msg, m=target_mode: self._on_search_failed(msg, target_mode=m),
            status_text=f"正在搜尋 GD「{keyword}」...",
            use_cancel_callback=True,
            suppress_error_dialog=True,
        )

    def _on_search_finished(self, tracks: list[GDTrack], *, target_mode: str | None = None) -> None:
        mode = target_mode if target_mode in ("gd", "local") else self._mode
        if self._searching_mode == mode:
            self._searching_mode = None
        if mode == "gd":
            self._gd_searched = True
            self._gd_last_error = ""
        elif mode == "local":
            self._local_last_error = ""
        if mode in self._workspace_states:
            self._workspace_states[mode].searched = True

        partial = list(getattr(self.pipeline.gd_client, "last_partial_failures", []) or [])
        if partial and tracks:
            failed_names = "、".join(gd_source_label(sid) for sid, _ in partial)
            self.toast.show_toast(f"{failed_names} 暫時異常，已顯示其他音源結果", level="warning", duration_ms=4200)

        if self._mode != mode:
            if mode in self._workspace_states:
                st = self._workspace_states[mode]
                st.candidates = list(tracks)
                st.source_filter = "all"
                st.selected_row = 0 if tracks else -1
            if self._mode == "queue" and self._inspector_owner_mode == mode:
                self._candidates = list(tracks)
                if tracks:
                    self._load_candidate_bundle(tracks[0], target_mode_override=mode)
            self.status_label.setText(f"搜尋完成：找到 {len(tracks)} 筆結果")
            return

        self._source_filter = "all"
        self.cand_table_wrap.set_loading(False)
        self.populate_candidates(tracks)
        if not tracks:
            self._sync_mode_ui()
            self.status_label.setText("查無相符歌曲，請調整關鍵字或切換音源")
            if mode == "local" and self._local_audio_path is not None and self._current_bundle is None:
                self._load_local_fallback_lyrics(reason="GD 查無相符曲目")
            return
        self.status_label.setText(f"找到 {len(tracks)} 筆結果，正在載入最佳匹配詳情...")
        self._suppress_table_select = True
        self.candidate_table.selectRow(0)
        self._suppress_table_select = False
        self._load_candidate_bundle(tracks[0])

    def _format_candidate_quality_cell(
        self,
        track: GDTrack,
        pal: Any,
    ) -> tuple[str, str, QColor | None]:
        """Format compact probed-quality text, tooltip, and color for candidate_table col 3."""
        key = (self.settings.gd_audio_br, track.source, track.id)
        if key in self._probed_qualities:
            q: AudioQualityInfo | None = self._probed_qualities[key]
            probed = True
        elif track.quality is not None:
            q = track.quality
            probed = True
        else:
            q = None
            probed = False

        if not probed:
            if key in getattr(self, "_probing_track_keys", ()):
                return "探測中...", "正在背景探測同曲最高音質...", QColor(pal.muted)
            return "—", "點擊後探測音質", QColor(pal.muted)
        if q is None:
            return "無串流", "無可用串流", QColor(pal.muted)

        text = q.compact_label()
        if q.downgraded_from_br is not None:
            tip = f"{q.quality_label()}（原音質無檔已降階）"
            color: QColor | None = QColor(pal.warning)
        elif q.is_24bit_lossless:
            tip = q.quality_label()
            color = QColor(pal.success)
        elif track.is_variant_penalized:
            tip = q.quality_label()
            color = QColor(pal.muted)
        else:
            tip = q.quality_label()
            color = None
        return text, tip, color

    def _apply_candidate_quality_cell(self, row: int, track: GDTrack, pal: Any | None = None) -> None:
        if row < 0 or row >= self.candidate_table.rowCount():
            return
        active_pal = pal or self._palette
        q_text, q_tip, q_color = self._format_candidate_quality_cell(track, active_pal)
        item = self.candidate_table.item(row, 3)
        if item is None:
            item = QTableWidgetItem(q_text)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.candidate_table.setItem(row, 3, item)
        else:
            item.setText(q_text)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        item.setToolTip(q_tip)
        if q_color is not None:
            item.setForeground(q_color)
        else:
            item.setForeground(QColor(active_pal.text))

    def _refresh_candidate_quality_column(self) -> None:
        if self._mode != "gd":
            return
        for row, track in enumerate(self._candidates):
            self._apply_candidate_quality_cell(row, track)
        self._cand_col_layout.refit()

    def _record_bundle_probed_qualities(self, bundle: TrackBundle) -> None:
        if bundle.local_audio_path is not None:
            return
        br = self.settings.gd_audio_br
        probed_tracks: list[GDTrack] = list(bundle.probed_counterparts)
        if not any(
            (c.source, c.id) == (bundle.selected_track.source, bundle.selected_track.id)
            for c in probed_tracks
        ):
            probed_tracks.append(bundle.selected_track)
        updated_keys: set[tuple[str, str]] = set()
        for pt in probed_tracks:
            self._probed_qualities[(br, pt.source, pt.id)] = pt.quality
            updated_keys.add((pt.source, pt.id))
        if self._mode == "gd" and updated_keys:
            changed = False
            for row, cand in enumerate(self._candidates):
                if (cand.source, cand.id) in updated_keys:
                    self._apply_candidate_quality_cell(row, cand)
                    changed = True
            if changed:
                self._cand_col_layout.refit()

    def populate_candidates(self, tracks: list[GDTrack]) -> None:
        """Render GD search candidates into the two-line candidate table."""
        self._candidates = list(tracks)
        if self._mode in self._workspace_states:
            self._workspace_states[self._mode].candidates = list(tracks)
        pal = self._palette
        self._suppress_table_select = True
        self.candidate_table.setRowCount(len(tracks))
        muted = QColor(pal.muted)
        for row, t in enumerate(tracks):
            sub_parts = [p for p in (t.artist_str, t.album) if p]
            main_item = QTableWidgetItem(t.name)
            main_item.setData(ROLE_PRIMARY, t.name)
            main_item.setData(ROLE_SUBTITLE, " · ".join(sub_parts))
            main_item.setData(ROLE_DIMMED, bool(t.is_variant_penalized))
            main_item.setData(ROLE_ICON_NAME, "disc" if t.source == "joox" else "music")
            main_item.setData(
                ROLE_ICON_COLOR,
                "muted" if t.is_variant_penalized else "accent",
            )

            src_item = QTableWidgetItem(t.source_label)
            src_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            ver_item = QTableWidgetItem("Live / 改編" if t.is_variant_penalized else "錄音室原版")
            ver_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if t.is_variant_penalized:
                src_item.setForeground(muted)
                ver_item.setForeground(muted)

            self.candidate_table.setItem(row, 0, main_item)
            self.candidate_table.setItem(row, 1, src_item)
            self.candidate_table.setItem(row, 2, ver_item)
            self._apply_candidate_quality_cell(row, t, pal)
        self._suppress_table_select = False
        self._refresh_candidate_duplicate_badges()
        if self._mode == "gd" and tracks:
            self._schedule_output_dir_refresh()
        self._cand_col_layout.refit()
        self.cand_table_wrap.set_empty(len(tracks) == 0)
        self._refresh_gd_queue_bar()
        if self._mode in ("gd", "local"):
            self._refresh_filter_bars()
            self.apply_sidebar_filter(self._source_filter)
        self._refresh_preview_transport_state()

    def _refresh_candidate_duplicate_badges(self) -> None:
        """Apply instant in-memory duplicate badges (`已擁有` / `已在佇列`) on GD candidate rows."""
        if not self._candidates or self.candidate_table.rowCount() != len(self._candidates):
            return
        if self._mode != "gd":
            for row in range(len(self._candidates)):
                item = self.candidate_table.item(row, 0)
                if item is not None:
                    item.setData(ROLE_BADGE_TEXT, "")
                    item.setData(ROLE_BADGE_COLOR, "")
            return
        hits = self._output_dir_index.lookup(
            self._candidates,
            output_dir=Path(self.settings.output_dir),
            queued_items=self._gd_queue,
        )
        for row, t in enumerate(self._candidates):
            item = self.candidate_table.item(row, 0)
            if item is None:
                continue
            badge = hits.get(f"{t.source}:{t.id}", "")
            item.setData(ROLE_BADGE_TEXT, badge)
            item.setData(ROLE_BADGE_COLOR, "accent" if badge == "已在佇列" else ("success" if badge else ""))
            if badge == "已擁有":
                item.setToolTip("已有同名音檔")
            elif badge == "已在佇列":
                item.setToolTip("已在下載佇列")
            else:
                item.setToolTip("")
        self.candidate_table.viewport().update()

    def _sync_candidate_table_selection(self, track: GDTrack) -> None:
        target_key = (track.source, track.id)
        for row, cand in enumerate(self._candidates):
            if (cand.source, cand.id) == target_key:
                if self.candidate_table.currentRow() != row:
                    self._suppress_table_select = True
                    self.candidate_table.selectRow(row)
                    self._suppress_table_select = False
                return

    def _on_candidate_selected(self) -> None:
        if self._suppress_table_select:
            return
        sel_model = self.candidate_table.selectionModel()
        if sel_model is not None and len(sel_model.selectedRows()) > 1:
            return
        row = self.candidate_table.currentRow()
        if 0 <= row < len(self._candidates):
            clicked = self._candidates[row]
            if self._mode == "gd" and self._select_probed_counterpart(clicked):
                return
            self._load_candidate_bundle(clicked)

    def _on_candidate_double_clicked(self, row: int, _col: int) -> None:
        if not (0 <= row < len(self._candidates)):
            return
        clicked = self._candidates[row]
        self._autoplay_after_bundle_load = True
        self._suppress_table_select = True
        self.candidate_table.selectRow(row)
        self._suppress_table_select = False
        if (
            self._current_bundle is not None
            and self._current_bundle.selected_track.source == clicked.source
            and self._current_bundle.selected_track.id == clicked.id
            and self._preview_source
        ):
            self._autoplay_after_bundle_load = False
            self._start_preview_playback(
                self._preview_source,
                cache_key=self._preview_cache_key,
                ext=self._preview_ext,
            )
            return
        if self._mode == "gd" and self._select_probed_counterpart(clicked):
            self._autoplay_after_bundle_load = False
            if self._preview_source:
                self._start_preview_playback(
                    self._preview_source,
                    cache_key=self._preview_cache_key,
                    ext=self._preview_ext,
                )
            return
        self._load_candidate_bundle(clicked)

    def _selected_candidate_rows(self) -> list[int]:
        sel_model = self.candidate_table.selectionModel()
        if sel_model is not None:
            rows = sorted({idx.row() for idx in sel_model.selectedRows() if 0 <= idx.row() < len(self._candidates)})
            if rows:
                return rows
        cur = self.candidate_table.currentRow()
        return [cur] if 0 <= cur < len(self._candidates) else []

    def _on_candidate_context_menu(self, pos: Any) -> None:
        row = self.candidate_table.rowAt(pos.y())
        if not (0 <= row < len(self._candidates)):
            return
        rows = self._selected_candidate_rows()
        if row not in rows:
            rows = [row]

        menu = StyledMenu(self)
        act_preview = menu.addAction("載入詳情")
        act_queue = menu.addAction(f"加入下載佇列（{len(rows)} 首）") if self._mode == "gd" else None
        act_copy = menu.addAction("複製歌手與歌名")

        chosen = menu.exec(self.candidate_table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == act_preview:
            self._load_candidate_bundle(self._candidates[row])
        elif act_queue is not None and chosen == act_queue:
            self._add_selected_to_gd_queue(rows)
        elif chosen == act_copy:
            t = self._candidates[row]
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(f"{t.artist_str} - {t.name}".strip(" -"))
            self.status_label.setText(f"已複製：{t.artist_str} - {t.name}")
            self.toast.show_toast(f"已複製：{t.artist_str} - {t.name}", level="info")

    def _clear_probing_track_keys(self) -> None:
        probing = getattr(self, "_probing_track_keys", None)
        if not probing:
            return
        cleared_pairs = {(src, tid) for _br, src, tid in probing}
        probing.clear()
        if self._mode == "gd" and cleared_pairs:
            changed = False
            for row, cand in enumerate(self._candidates):
                if (cand.source, cand.id) in cleared_pairs:
                    self._apply_candidate_quality_cell(row, cand)
                    changed = True
            if changed:
                self._cand_col_layout.refit()

    def _upgrade_current_bundle_track(
        self,
        probed: GDTrack,
        *,
        notify: bool = True,
        anchor_track: GDTrack | None = None,
    ) -> None:
        """Seamlessly upgrade the inspected GD bundle to a strictly better probed stream without jumping table rows."""
        bundle = self._current_bundle
        if bundle is None or bundle.local_audio_path is not None:
            return
        bundle.selected_track = probed
        self._record_bundle_probed_qualities(bundle)
        self._populate_audio_source_switcher(bundle)
        self._refresh_quality_badge(bundle)
        self.pipeline.update_cached_bundle(anchor_track or probed, bundle)

        playing_current = bool(
            self.audio_player.state in ("playing", "paused")
            and self._playing_source
            and self._playing_source == self._preview_source
        )
        if not playing_current:
            dur = probed.quality.duration_sec if probed.quality else None
            ckey = PreviewAudioCache.make_key(probed.source, probed.id, self.settings.gd_audio_br)
            ext = probed.quality.extension if (probed.quality and probed.quality.extension) else ".flac"
            self._update_preview_source(probed.audio_url or "", dur, cache_key=ckey, ext=ext)

        if self._effective_inspector_mode() == "gd":
            self._sync_candidate_table_selection(probed)
            self._snapshot_workspace_state("gd")

        if notify and probed.quality is not None:
            q_lbl = probed.quality.compact_label()
            if playing_current:
                self.toast.show_toast(f"已於背景發現更高音質：{probed.source_label}（{q_lbl}）", level="info")
            else:
                self.toast.show_toast(f"已自動升級為 {probed.source_label}（{q_lbl}）", level="info")

    def _start_progressive_quality_probe(
        self,
        bundle: TrackBundle,
        *,
        anchor_track: GDTrack | None = None,
    ) -> bool:
        """Launch Layer-1 background progressive quality probing for same-song editions under quota reserve."""
        if self._is_closing or bundle.local_audio_path is not None:
            return False
        if self._workers.is_active_queue_job or self._workers.is_foreground_busy():
            return False
        cands = (
            list(self._workspace_states["gd"].candidates)
            if (self._mode != "gd" and self._workspace_states["gd"].candidates)
            else list(self._candidates)
        )
        if not self.pipeline.has_progressive_probe_work(bundle, cands):
            return False

        anchor = anchor_track or bundle.selected_track
        target_br = self.settings.gd_audio_br
        probed_keys = {(c.source, c.id) for c in bundle.probed_counterparts}
        probed_keys.add((bundle.selected_track.source, bundle.selected_track.id))
        pending_targets = self.pipeline._collect_same_song_probe_targets(
            bundle.selected_track,
            cands,
            exclude_keys=probed_keys,
            max_per_source=2,
        )

        self._clear_probing_track_keys()
        if pending_targets:
            for tgt in pending_targets:
                self._probing_track_keys.add((target_br, tgt.source, tgt.id))
            if self._mode == "gd":
                tgt_pairs = {(t.source, t.id) for t in pending_targets}
                for row, cand in enumerate(self._candidates):
                    if (cand.source, cand.id) in tgt_pairs:
                        self._apply_candidate_quality_cell(row, cand)
                self._cand_col_layout.refit()

        bundle_ref = bundle

        def _on_item(_idx: int, payload: Any) -> None:
            if self._is_closing or not isinstance(payload, tuple) or len(payload) != 2:
                return
            probed, _is_rescued = payload
            if not isinstance(probed, GDTrack):
                return
            self._probing_track_keys.discard((target_br, probed.source, probed.id))
            self._probed_qualities[(target_br, probed.source, probed.id)] = probed.quality
            if self._mode == "gd":
                updated_row = False
                for row, cand in enumerate(self._candidates):
                    if (cand.source, cand.id) == (probed.source, probed.id):
                        self._apply_candidate_quality_cell(row, cand)
                        updated_row = True
                if updated_row:
                    self._cand_col_layout.refit()

            if self._current_bundle is not bundle_ref:
                return
            if not probed.audio_url or probed.quality is None:
                self._populate_audio_source_switcher(bundle_ref)
                return

            bundle_ref.probed_counterparts = [
                c for c in bundle_ref.probed_counterparts if (c.source, c.id) != (probed.source, probed.id)
            ] + [probed]
            self._populate_audio_source_switcher(bundle_ref)

            user_locked = self._user_locked_audio_source_bundle_id == id(bundle_ref)
            cur = bundle_ref.selected_track
            strict_need = self.settings.effective_strict_24bit
            strict_upgrade = bool(
                strict_need
                and probed.quality.is_24bit_lossless
                and not (cur.quality is not None and cur.quality.is_24bit_lossless)
            )
            strictly_better = audio_quality_rank(probed) > audio_quality_rank(cur)
            if (not user_locked) and (not self._workers.is_foreground_busy()) and (strict_upgrade or strictly_better):
                self._upgrade_current_bundle_track(probed, notify=True, anchor_track=anchor)
            elif self._effective_inspector_mode() == "gd":
                self._snapshot_workspace_state("gd")

        def _on_done(_res: Any) -> None:
            self._clear_probing_track_keys()
            if self._current_bundle is bundle_ref:
                self._populate_audio_source_switcher(bundle_ref)

        self._workers.launch_background_probe(
            self.pipeline.probe_same_song_progressive,
            bundle_ref,
            cands,
            on_item=_on_item,
            on_success=_on_done,
            on_error=lambda _msg: self._clear_probing_track_keys(),
        )
        return True

    def _on_bundle_ready_for_mode(
        self,
        bundle: TrackBundle,
        target_mode: str,
        *,
        anchor_track: GDTrack | None = None,
    ) -> None:
        self._record_bundle_probed_qualities(bundle)
        if self._mode == target_mode or (self._mode == "queue" and self._inspector_owner_mode == target_mode):
            self.apply_bundle_to_ui(bundle)
            if target_mode in self._workspace_states:
                self._snapshot_workspace_state(target_mode)
            if target_mode == "gd" and bundle.local_audio_path is None:
                self._start_progressive_quality_probe(bundle, anchor_track=anchor_track)
            return
        if target_mode in self._workspace_states:
            st = self._workspace_states[target_mode]
            t = bundle.selected_track
            st.bundle = bundle
            st.cover = bundle.cover
            st.cover_candidates = list(bundle.cover_candidates) if bundle.cover_candidates else ([bundle.cover] if bundle.cover is not None else [])
            st.active_cover_idx = 0 if st.cover_candidates else -1
            st.original_meta = dict(bundle.original_meta) if bundle.local_audio_path is not None else {}
            st.title = t.name
            st.artist = t.artist_str
            st.album = t.album
            st.track_number = st.original_meta.get("track_number", "")
            st.year = st.original_meta.get("year", "")
            st.album_artist = st.original_meta.get("album_artist", "")
            st.lyric_candidates = list(bundle.lyric_candidates)
            st.active_lyric_idx = (
                bundle.lyric_candidates.index(bundle.lyrics)
                if bundle.lyrics is not None and bundle.lyrics in bundle.lyric_candidates
                else (0 if bundle.lyric_candidates else -1)
            )
            st.lyrics = bundle.lyrics.text if bundle.lyrics is not None else ""
            st.raw_lyric_offset_ms = 0
            if bundle.local_audio_path is not None:
                st.preview_source = str(bundle.local_audio_path)
                st.preview_cache_key = ""
                st.preview_ext = bundle.local_audio_path.suffix.lower() or ".flac"
                st.preview_duration = float(bundle.local_quality.duration_sec or 0.0) if bundle.local_quality else 0.0
                if bundle.local_quality is not None:
                    st.quality_text = f"本地音質：{bundle.local_quality.quality_label()}"
                    st.quality_tooltip = ""
                    st.quality_state = "hi_res" if bundle.local_quality.is_24bit_lossless else "standard"
                st.quality_options = []
                st.quality_current_idx = -1
            else:
                st.preview_source = t.audio_url or ""
                st.preview_cache_key = PreviewAudioCache.make_key(t.source, t.id, self.settings.gd_audio_br)
                st.preview_ext = t.quality.extension if (t.quality and t.quality.extension) else ".flac"
                st.preview_duration = float(t.quality.duration_sec or 0.0) if t.quality else 0.0
                st.quality_text = self._format_gd_quality_text(t)
                st.quality_state = (
                    "neutral" if t.quality is None else ("hi_res" if t.quality.is_24bit_lossless else "standard")
                )
                playable = [c for c in bundle.probed_counterparts if c.audio_url and c.quality is not None]
                if len(playable) >= 2:
                    cur_key = (t.source, t.id)
                    st.quality_options = [
                        (self._format_gd_quality_text(c, include_strict_hint=False), c) for c in playable
                    ]
                    st.quality_current_idx = next(
                        (i for i, c in enumerate(playable) if (c.source, c.id) == cur_key),
                        0,
                    )
                else:
                    st.quality_options = []
                    st.quality_current_idx = -1
                tip_parts: list[str] = []
                if t.quality is not None and t.quality.downgraded_from_br is not None:
                    orig_lbl = gd_quality_label(t.quality.downgraded_from_br, short=True)
                    tip_parts.append(f"原音質（{orig_lbl}）無檔已降階")
                if len(playable) >= 2:
                    tip_parts.append("點擊切換音源")
                st.quality_tooltip = " · ".join(tip_parts)

    def _load_candidate_bundle(
        self,
        track: GDTrack,
        *,
        target_mode_override: str | None = None,
    ) -> None:
        eff_mode = target_mode_override or self._effective_inspector_mode()
        target_mode = eff_mode if eff_mode in ("gd", "local") else "gd"
        if target_mode == "local":
            if self._local_audio_path is None or not self._local_audio_path.is_file():
                QMessageBox.information(self, "提示", "請先選擇或拖放一個本地音訊檔案。")
                return
            self._launch_worker(
                self.pipeline.prepare_local_bundle,
                self._local_audio_path,
                track,
                on_success=lambda b, m=target_mode: self._on_bundle_ready_for_mode(b, m),
                status_text="正在取得封面與逐字歌詞...",
                use_status_callback=True,
                use_cancel_callback=True,
            )
        else:
            cands = (
                list(self._workspace_states["gd"].candidates)
                if (self._mode != "gd" and self._workspace_states["gd"].candidates)
                else list(self._candidates)
            )
            configured = self.pipeline.resolve_search_sources(self.settings.gd_source_mode)
            need_immediate_rescue = bool(configured and track.source not in configured)
            extra_prep: dict[str, Any] = {"cross_source_rescue": True} if need_immediate_rescue else {}
            self._launch_worker(
                self.pipeline.prepare_gd_bundle,
                track,
                cands,
                on_success=lambda b, m=target_mode, a=track: self._on_bundle_ready_for_mode(b, m, anchor_track=a),
                status_text="正在取得音質與歌詞...",
                use_status_callback=True,
                use_cancel_callback=True,
                **extra_prep,
            )
