"""Inspector controller: track metadata editor, tag diff, audio preview sync, cover art, and lyrics tools."""

from __future__ import annotations

from pathlib import Path
import random
import time

from PySide6.QtCore import QEasingCurve, QVariantAnimation, Qt
from PySide6.QtGui import QPixmap, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QTextEdit

from ..audio_player import format_mmss_hundredths
from ..lyrics_service import (
    find_active_lyric_line_from_index,
    parse_lyric_timestamps,
    reformat_lyric_result,
    shift_lddc_lyrics,
    shift_lrc_timestamps,
)
from ..matcher import is_same_song
from ..models import CoverArt, GDTrack, LyricResult, LyricsStyle, TrackBundle, gd_quality_label
from ..preview_cache import PreviewAudioCache
from ..tagger import load_cover_from_file, sanitize_filename
from .dpi_utils import render_hidpi_cover_pixmap
from .icons import make_icon
from .theme import lyric_highlight_colors

PREVIEW_URL_STALE_SEC = 480.0  # Proactively refresh remote GD stream URLs after 8 min idle (before 10-15 min CDN expiry)


class _InspectorMixin:
    """Right-side track detail editor, live preview playback sync, cover actions, and lyrics editor."""

    def apply_bundle_to_ui(self, bundle: TrackBundle, *, apply_cover: bool = True) -> None:
        """Populate right-side preview, metadata inputs, cover, quality badge, and lyrics."""
        self._suppress_editor_sync = True
        self._current_bundle = bundle
        self._original_meta = dict(bundle.original_meta) if bundle.local_audio_path is not None else {}
        t = bundle.selected_track
        self.title_edit.setText(t.name)
        self.artist_edit.setText(t.artist_str)
        self.album_edit.setText(t.album)
        self.track_num_edit.setText(self._original_meta.get("track_number", ""))
        self.year_edit.setText(self._original_meta.get("year", ""))
        self.album_artist_edit.setText(self._original_meta.get("album_artist", ""))

        if apply_cover:
            cands = list(bundle.cover_candidates) if bundle.cover_candidates else ([bundle.cover] if bundle.cover is not None else [])
            self._set_cover_candidates(cands, bundle.cover)
        self._record_bundle_probed_qualities(bundle)
        self._populate_audio_source_switcher(bundle)
        self._refresh_quality_badge(bundle)
        note = bundle.selection_note.strip()
        if bundle.local_audio_path is None:
            if "原音源" in note and "已自動改選" in note:
                self.toast.show_toast(f"原音源無串流，已改選 {t.source_label}", level="warning")
            elif "已自動改選" in note:
                q_tag = f"（{t.quality.compact_label()}）" if t.quality is not None else ""
                self.toast.show_toast(f"已擇優為 {t.source_label}{q_tag}", level="info")
            elif t.quality is not None and t.quality.downgraded_from_br is not None:
                self.toast.show_toast(
                    f"{t.source_label} 原音質無檔，已降階為 {t.quality.compact_label()}",
                    level="warning",
                )
            elif t.quality is None and note:
                self.toast.show_toast(note, level="warning")

        self._populate_lyric_candidates(bundle.lyric_candidates, bundle.lyrics)
        self._highlight_lyric_line(None)
        if bundle.local_audio_path is not None:
            dur = bundle.local_quality.duration_sec if bundle.local_quality else None
            self._update_preview_source(str(bundle.local_audio_path), dur)
        else:
            dur = bundle.selected_track.quality.duration_sec if bundle.selected_track.quality else None
            ckey = PreviewAudioCache.make_key(t.source, t.id, self.settings.gd_audio_br)
            ext = (t.quality.extension if t.quality and t.quality.extension else ".flac")
            for cp in bundle.probed_counterparts:
                if cp.audio_url:
                    self._mark_preview_url_fresh(cp.audio_url, force=False)
            self._update_preview_source(t.audio_url or "", dur, cache_key=ckey, ext=ext)
            if self._effective_inspector_mode() == "gd":
                self._sync_candidate_table_selection(bundle.selected_track)
        self._suppress_editor_sync = False
        self._sync_lyrics_action_buttons()
        self._refresh_tag_diff()
        self._update_export_enabled()
        self.status_label.setText("已備妥")
        if getattr(self, "_autoplay_after_bundle_load", False):
            self._autoplay_after_bundle_load = False
            if self._preview_source:
                self._start_preview_playback(
                    self._preview_source,
                    cache_key=self._preview_cache_key,
                    ext=self._preview_ext,
                )

    def _format_gd_quality_text(
        self,
        track: GDTrack,
        *,
        include_strict_hint: bool = True,
        include_album: bool = False,
    ) -> str:
        q = track.quality
        if q is None:
            return "無法取得音訊串流"
        alb_part = f" · {track.album.strip()}" if (include_album and track.album.strip()) else ""
        src_suffix = f" ({track.source_label}{alb_part})"
        if q.is_24bit_lossless:
            detail = q.quality_label().replace("24-bit FLAC · ", "")
            return f"24-bit 無損 · {detail}{src_suffix}"
        downgrade_suffix = " · 已降階" if q.downgraded_from_br is not None else ""
        strict_suffix = " · 需 24-bit" if (include_strict_hint and self.settings.effective_strict_24bit) else ""
        return f"{q.quality_label()}{downgrade_suffix}{src_suffix}{strict_suffix}"

    def _populate_audio_source_switcher(self, bundle: TrackBundle) -> None:
        if bundle.local_audio_path is not None:
            self.quality_badge.set_options([])
            return
        playable = [
            c for c in bundle.probed_counterparts
            if c.audio_url and c.quality is not None
        ]
        probed_keys = {(c.source, c.id) for c in bundle.probed_counterparts}
        probed_keys.add((bundle.selected_track.source, bundle.selected_track.id))
        probed_sources = {c.source for c in bundle.probed_counterparts}
        probed_sources.add(bundle.selected_track.source)
        unprobed_alts: list[GDTrack] = []
        seen_alt_sources: set[str] = set()
        cand_pool = (
            self._workspace_states["gd"].candidates
            if (self._mode != "gd" and self._workspace_states["gd"].candidates)
            else self._candidates
        )
        for cand in cand_pool:
            if (cand.source, cand.id) in probed_keys:
                continue
            if cand.source in probed_sources or cand.source in seen_alt_sources:
                continue
            if cand.quality is not None or (self.settings.gd_audio_br, cand.source, cand.id) in self._probed_qualities:
                continue
            if is_same_song(bundle.selected_track, cand):
                unprobed_alts.append(cand)
                seen_alt_sources.add(cand.source)

        source_counts: dict[str, int] = {}
        for cand in playable:
            source_counts[cand.source] = source_counts.get(cand.source, 0) + 1

        if len(playable) >= 2 or (playable and unprobed_alts):
            selected_idx = 0
            cur_key = (bundle.selected_track.source, bundle.selected_track.id)
            items: list[tuple[str, object]] = []
            for idx, cand in enumerate(playable):
                dup_src = source_counts.get(cand.source, 0) >= 2
                items.append(
                    (self._format_gd_quality_text(cand, include_strict_hint=False, include_album=dup_src), cand)
                )
                if (cand.source, cand.id) == cur_key:
                    selected_idx = idx
            for alt in unprobed_alts:
                items.append((f"按需探測 {alt.source_label} 同曲音質...", ("probe_counterpart", alt)))
            self.quality_badge.set_options(items, current_index=selected_idx)
        else:
            self.quality_badge.set_options([])

    def _select_probed_counterpart(self, track: GDTrack) -> bool:
        if self._current_bundle is None or self._current_bundle.local_audio_path is not None:
            return False
        target_key = (track.source, track.id)
        for idx in range(self.quality_badge.option_count()):
            cand = self.quality_badge.option_data(idx)
            if isinstance(cand, GDTrack) and (cand.source, cand.id) == target_key:
                self.quality_badge.select_option(idx, emit=True)
                return True
        return False

    def _on_audio_source_changed(self, index: int) -> None:
        if self._current_bundle is None or self._current_bundle.local_audio_path is not None:
            return
        chosen = self.quality_badge.option_data(index)
        if isinstance(chosen, tuple) and len(chosen) == 2 and chosen[0] == "probe_counterpart":
            alt_track = chosen[1]
            if not isinstance(alt_track, GDTrack) or self._workers.is_foreground_busy():
                return
            bundle_ref = self._current_bundle
            target_br = self.settings.gd_audio_br

            def _on_probed(probed: GDTrack) -> None:
                if self._current_bundle is not bundle_ref:
                    return
                if not probed.audio_url or probed.quality is None:
                    self.toast.show_toast(f"{alt_track.source_label} 無可用串流", level="warning")
                    self._populate_audio_source_switcher(bundle_ref)
                    return
                bundle_ref.probed_counterparts = [
                    c for c in bundle_ref.probed_counterparts if (c.source, c.id) != (probed.source, probed.id)
                ] + [probed]
                bundle_ref.selected_track = probed
                self._record_bundle_probed_qualities(bundle_ref)
                self._populate_audio_source_switcher(bundle_ref)
                self._refresh_quality_badge(bundle_ref)
                dur = probed.quality.duration_sec if probed.quality else None
                ckey = PreviewAudioCache.make_key(probed.source, probed.id, target_br)
                ext = probed.quality.extension if probed.quality and probed.quality.extension else ".flac"
                self._update_preview_source(probed.audio_url, dur, cache_key=ckey, ext=ext)
                if self._effective_inspector_mode() == "gd":
                    self._sync_candidate_table_selection(probed)
                q_lbl = probed.quality.quality_label()
                self.status_label.setText(f"已切換音源：{probed.source_label}（{q_lbl}）")

            self._launch_worker(
                self.pipeline.gd_client.probe_track_audio,
                alt_track,
                br=target_br,
                on_success=_on_probed,
                status_text=f"正在探測 {alt_track.source_label} 同曲音質...",
                use_cancel_callback=True,
            )
            return

        if not isinstance(chosen, GDTrack):
            return
        self._user_locked_audio_source_bundle_id = id(self._current_bundle)
        self._current_bundle.selected_track = chosen
        if chosen.quality is not None and chosen.quality.downgraded_from_br is not None:
            self.toast.show_toast(
                f"{chosen.source_label} 原音質無檔，已降階為 {chosen.quality.compact_label()}",
                level="warning",
            )
        self._refresh_quality_badge(self._current_bundle)
        dur = chosen.quality.duration_sec if chosen.quality else None
        ckey = PreviewAudioCache.make_key(chosen.source, chosen.id, self.settings.gd_audio_br)
        ext = chosen.quality.extension if chosen.quality and chosen.quality.extension else ".flac"
        self._update_preview_source(chosen.audio_url or "", dur, cache_key=ckey, ext=ext)
        if self._effective_inspector_mode() == "gd":
            self._sync_candidate_table_selection(chosen)
        q_lbl = chosen.quality.quality_label() if chosen.quality else ""
        self.status_label.setText(
            f"已切換音源：{chosen.source_label}（{q_lbl}）" if q_lbl else f"已切換音源：{chosen.source_label}"
        )

    def _refresh_tag_diff(self) -> None:
        if self._effective_inspector_mode() == "gd" or not self._original_meta:
            for ed in (
                self.title_edit,
                self.artist_edit,
                self.album_edit,
                self.track_num_edit,
                self.year_edit,
                self.album_artist_edit,
            ):
                self._set_widget_prop(ed, "fieldChanged", "false")
            self.tag_diff_label.setVisible(False)
            self.tag_diff_label.setText("")
            return

        pairs = (
            ("歌名", self.title_edit, self._original_meta.get("title", "")),
            ("歌手", self.artist_edit, self._original_meta.get("artist", "")),
            ("專輯", self.album_edit, self._original_meta.get("album", "")),
            ("曲號", self.track_num_edit, self._original_meta.get("track_number", "")),
            ("年份", self.year_edit, self._original_meta.get("year", "")),
            ("專輯歌手", self.album_artist_edit, self._original_meta.get("album_artist", "")),
        )
        diffs: list[str] = []
        for label, widget, old_val in pairs:
            new_val = widget.text().strip()
            changed = bool(new_val and new_val != old_val)
            self._set_widget_prop(widget, "fieldChanged", "true" if changed else "false")
            if changed:
                diffs.append(f"{label} {old_val or '(空)'}→{new_val}")

        if self._current_cover is not None:
            diffs.append("取代封面" if self._original_meta.get("has_cover") else "+封面")
        if self.lyrics_edit.toPlainText().strip():
            diffs.append("更新歌詞" if self._original_meta.get("has_lyrics") else "+歌詞")

        self.tag_diff_label.setText("標籤變更：" + " · ".join(diffs) if diffs else "")
        self.tag_diff_label.setVisible(bool(diffs))

    def _refresh_quality_badge(self, bundle: TrackBundle) -> None:
        tip_parts: list[str] = []
        if bundle.local_quality is not None:
            q = bundle.local_quality
            state = "hi_res" if q.is_24bit_lossless else "standard"
            self.quality_badge.setText(f"本地音質：{q.quality_label()}")
        else:
            q = bundle.selected_track.quality
            state = "neutral" if q is None else ("hi_res" if q.is_24bit_lossless else "standard")
            self.quality_badge.setText(self._format_gd_quality_text(bundle.selected_track))
            if q is not None and q.downgraded_from_br is not None:
                orig_lbl = gd_quality_label(q.downgraded_from_br, short=True)
                tip_parts.append(f"原音質（{orig_lbl}）無檔已降階")
            if self.quality_badge.has_dropdown:
                tip_parts.append("點擊切換音源")

        self.quality_badge.setToolTip(" · ".join(tip_parts))
        self._set_widget_prop(self.quality_badge, "qualityState", state)
        self._update_export_enabled()

    def _update_export_enabled(self) -> None:
        eff_mode = self._effective_inspector_mode()
        if eff_mode == "batch":
            enabled = any(it.checked for it in self._batch_items)
        elif self._current_bundle is None:
            enabled = False
        elif self._current_bundle.local_audio_path is not None:
            enabled = self._current_bundle.local_audio_path.is_file()
        else:
            q = self._current_bundle.selected_track.quality
            enabled = bool(
                self._current_bundle.selected_track.audio_url
                and q is not None
                and (not self.settings.effective_strict_24bit or q.is_24bit_lossless)
            )
        self.export_btn.setEnabled(enabled and not self._foreground_busy)

    # --- Audio Preview Bar & Live Sync Highlight ---

    def _invalidate_lyric_ts_cache(self) -> None:
        self._lyric_ts_cache = None

    def _sync_lyrics_action_buttons(self) -> None:
        has_text = bool(self.lyrics_edit.toPlainText().strip())
        self.save_lyrics_btn.setEnabled(has_text)
        if hasattr(self, "clear_lyrics_btn"):
            self.clear_lyrics_btn.setEnabled(has_text)
        if hasattr(self, "refetch_lyrics_btn"):
            if self.settings.lyrics_style == LyricsStyle.NONE:
                self.refetch_lyrics_btn.setEnabled(False)
                self.refetch_lyrics_btn.setToolTip("無歌詞模式")
            else:
                busy = bool(getattr(self, "_foreground_busy", False))
                self.refetch_lyrics_btn.setEnabled(not busy and bool(self.title_edit.text().strip()))
                self.refetch_lyrics_btn.setToolTip("重抓歌詞")

    def _on_lyrics_text_changed(self) -> None:
        self._invalidate_lyric_ts_cache()
        if not self._suppress_editor_sync:
            has_text = bool(self.lyrics_edit.toPlainText().strip())
            if has_text:
                self._lyrics_cleared = False
            show_offset = self.settings.lyrics_style not in (LyricsStyle.PLAIN_TEXT, LyricsStyle.NONE)
            self.lyric_offset_spin.setEnabled(show_offset and has_text)
        self._sync_lyrics_action_buttons()
        self._on_editor_field_changed()

    def _sync_copy_url_visibility(self) -> None:
        is_http = self._effective_inspector_mode() == "gd" and self._preview_source.startswith(("http://", "https://"))
        self.copy_url_btn.setVisible(is_http)
        self.copy_url_btn.setEnabled(is_http)

    def _visible_playable_rows(self, mode: str | None = None) -> list[int]:
        eff_mode = mode if mode in ("gd", "local", "batch") else self._effective_inspector_mode()
        if eff_mode in ("gd", "local"):
            return [
                r
                for r in range(self.candidate_table.rowCount())
                if not self.candidate_table.isRowHidden(r) and r < len(self._candidates)
            ]
        if eff_mode == "batch":
            return [
                r
                for r in range(self.batch_table.rowCount())
                if not self.batch_table.isRowHidden(r) and r < len(self._batch_items)
            ]
        return []

    def _is_preview_showing_playing(self) -> bool:
        if not self._playing_source:
            return True
        return bool(self._preview_source) and self._preview_source == self._playing_source

    def _refresh_preview_transport_state(self) -> None:
        has_src = bool(self._preview_source)
        showing_playing = self._is_preview_showing_playing()
        state = self.audio_player.state if showing_playing else "stopped"
        is_active = state in ("playing", "paused")
        visible_rows = self._visible_playable_rows()
        can_step = len(visible_rows) >= 2
        self.preview_play_btn.setEnabled(has_src or bool(visible_rows))
        self.preview_prev_btn.setEnabled(can_step)
        self.preview_next_btn.setEnabled(can_step)
        can_seek = has_src and (is_active or self._preview_duration > 0.0)
        self.preview_back10_btn.setEnabled(can_seek)
        self.preview_fwd10_btn.setEnabled(can_seek)
        self.preview_slider.setEnabled(is_active or (has_src and self._preview_duration > 0.0))
        self._refresh_preview_transport_icons()

    def _refresh_preview_transport_icons(self) -> None:
        pal = self._palette
        showing_playing = self._is_preview_showing_playing()
        state = self.audio_player.state if showing_playing else "stopped"
        play_icon = "pause" if state == "playing" else "play"
        play_col = (
            pal.accent
            if state == "playing"
            else (pal.text if self.preview_play_btn.isEnabled() else pal.text_tertiary)
        )
        self.preview_play_btn.setIcon(make_icon(play_icon, play_col, size=16))
        self.preview_play_btn.setToolTip("暫停" if state == "playing" else "播放")

        shuf_on = bool(getattr(self, "_preview_shuffle", False))
        self.preview_shuffle_btn.setChecked(shuf_on)
        self.preview_shuffle_btn.setIcon(
            make_icon("shuffle" if shuf_on else "shuffle_off", pal.accent if shuf_on else pal.muted, size=15)
        )
        self.preview_shuffle_btn.setToolTip("隨機播放：開啟" if shuf_on else "隨機播放：關閉")

        rep_mode = str(getattr(self, "_preview_repeat", "off"))
        rep_icon = {"all": "repeat", "one": "repeat_one"}.get(rep_mode, "repeat_off")
        rep_col = pal.accent if rep_mode != "off" else pal.muted
        rep_tip = {"all": "循環模式：列表", "one": "循環模式：單曲"}.get(rep_mode, "循環模式：關閉")
        self.preview_repeat_btn.setChecked(rep_mode != "off")
        self.preview_repeat_btn.setIcon(make_icon(rep_icon, rep_col, size=15))
        self.preview_repeat_btn.setToolTip(rep_tip)

        step_col = pal.text if self.preview_prev_btn.isEnabled() else pal.text_tertiary
        self.preview_prev_btn.setIcon(make_icon("skip_prev", step_col, size=15))
        self.preview_next_btn.setIcon(make_icon("skip_next", step_col, size=15))

        seek_col = pal.text if self.preview_back10_btn.isEnabled() else pal.text_tertiary
        self.preview_back10_btn.setIcon(make_icon("rewind_10", seek_col, size=16))
        self.preview_fwd10_btn.setIcon(make_icon("forward_10", seek_col, size=16))
        self._refresh_now_playing_bar()

    def _toggle_preview_shuffle(self) -> None:
        self._preview_shuffle = not bool(getattr(self, "_preview_shuffle", False))
        self._refresh_preview_transport_icons()

    def _cycle_preview_repeat(self) -> None:
        order = ("off", "all", "one")
        cur = str(getattr(self, "_preview_repeat", "off"))
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "off"
        self._preview_repeat = nxt
        self._refresh_preview_transport_icons()

    def _step_preview_track(self, delta: int, *, autoplay: bool = True, mode_override: str | None = None) -> None:
        eff_mode = mode_override if mode_override in ("gd", "local", "batch") else self._effective_inspector_mode()
        rows = self._visible_playable_rows(eff_mode)
        if not rows:
            return
        if eff_mode in ("gd", "local"):
            cur = self.candidate_table.currentRow()
            if getattr(self, "_preview_shuffle", False) and delta > 0 and len(rows) > 1:
                pool = [r for r in rows if r != cur]
                target_row = random.choice(pool)
            elif cur in rows:
                idx = (rows.index(cur) + delta) % len(rows)
                target_row = rows[idx]
            else:
                target_row = rows[0] if delta >= 0 else rows[-1]

            self._autoplay_after_bundle_load = autoplay
            self._suppress_table_select = True
            self.candidate_table.selectRow(target_row)
            self._suppress_table_select = False
            if eff_mode in self._workspace_states:
                self._workspace_states[eff_mode].selected_row = target_row
            clicked = self._candidates[target_row]
            if eff_mode == "gd" and self._select_probed_counterpart(clicked):
                self._autoplay_after_bundle_load = False
                if autoplay and self._preview_source:
                    self._start_preview_playback(
                        self._preview_source,
                        cache_key=self._preview_cache_key,
                        ext=self._preview_ext,
                    )
                return
            if eff_mode == self._effective_inspector_mode():
                self._load_candidate_bundle(clicked)
            else:
                self._load_candidate_bundle(clicked, target_mode_override=eff_mode)
        elif eff_mode == "batch":
            cur = self.batch_table.currentRow()
            if getattr(self, "_preview_shuffle", False) and delta > 0 and len(rows) > 1:
                pool = [r for r in rows if r != cur]
                target_row = random.choice(pool)
            elif cur in rows:
                idx = (rows.index(cur) + delta) % len(rows)
                target_row = rows[idx]
            else:
                target_row = rows[0] if delta >= 0 else rows[-1]
            self._active_batch_idx = target_row
            self.batch_table.selectRow(target_row)
            if self._mode != "batch" and 0 <= target_row < len(self._batch_items):
                self._apply_batch_item_to_right_pane(self._batch_items[target_row])
            if autoplay and self._preview_source:
                self._start_preview_playback(self._preview_source)

    def _mark_preview_url_fresh(self, url: str, *, force: bool = False) -> None:
        clean = str(url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return
        store = getattr(self, "_preview_url_fetched_at", None)
        if store is None:
            store = {}
            self._preview_url_fetched_at = store
        if force or clean not in store:
            store[clean] = time.monotonic()
            if len(store) > 64:
                oldest = min(store, key=store.__getitem__)
                store.pop(oldest, None)

    def _is_preview_url_stale(self, url: str) -> bool:
        clean = str(url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return False
        store = getattr(self, "_preview_url_fetched_at", None)
        if not store or clean not in store:
            return False
        return (time.monotonic() - store[clean]) >= PREVIEW_URL_STALE_SEC

    def _resolve_preview_track(self, source_url: str) -> GDTrack | None:
        clean = str(source_url or "").strip()
        if not clean.startswith(("http://", "https://")):
            return None
        playing_tr = getattr(self, "_playing_track", None)
        if playing_tr is not None and playing_tr.audio_url == clean:
            return playing_tr
        bundle = self._current_bundle
        if bundle is not None and bundle.local_audio_path is None:
            if bundle.selected_track.audio_url == clean:
                return bundle.selected_track
            for cand in bundle.probed_counterparts:
                if cand.audio_url == clean:
                    return cand
        gd_st = self._workspace_states.get("gd") if hasattr(self, "_workspace_states") else None
        if gd_st is not None and gd_st.bundle is not None and gd_st.bundle.local_audio_path is None:
            if gd_st.bundle.selected_track.audio_url == clean:
                return gd_st.bundle.selected_track
            for cand in gd_st.bundle.probed_counterparts:
                if cand.audio_url == clean:
                    return cand
        if clean == self._playing_source and playing_tr is not None:
            return playing_tr
        if clean == self._preview_source and bundle is not None and bundle.local_audio_path is None:
            return bundle.selected_track
        return None

    def _apply_refreshed_preview_track(self, old_url: str, old_track: GDTrack, refreshed: GDTrack) -> None:
        """Propagate freshly fetched same-source stream URL/metadata back into inspector, table, and playback state."""
        new_url = (refreshed.audio_url or "").strip()
        if not new_url:
            return
        self._mark_preview_url_fresh(new_url, force=True)
        old_key = (old_track.source, old_track.id)
        new_ckey = PreviewAudioCache.make_key(refreshed.source, refreshed.id, self.settings.gd_audio_br)
        new_ext = (refreshed.quality.extension if refreshed.quality and refreshed.quality.extension else ".flac")
        new_dur = (
            float(refreshed.quality.duration_sec)
            if (refreshed.quality and refreshed.quality.duration_sec and refreshed.quality.duration_sec > 0)
            else 0.0
        )

        def _patch_bundle(b: TrackBundle | None) -> bool:
            if b is None or b.local_audio_path is not None:
                return False
            changed = False
            new_counterparts: list[GDTrack] = []
            replaced_cp = False
            for c in b.probed_counterparts:
                if (c.source, c.id) == old_key or (old_url and c.audio_url == old_url):
                    new_counterparts.append(refreshed)
                    replaced_cp = True
                    changed = True
                else:
                    new_counterparts.append(c)
            if replaced_cp:
                b.probed_counterparts = new_counterparts
            if (b.selected_track.source, b.selected_track.id) == old_key or (
                old_url and b.selected_track.audio_url == old_url
            ):
                b.selected_track = refreshed
                changed = True
            return changed

        cur_patched = _patch_bundle(self._current_bundle)
        gd_st = self._workspace_states.get("gd") if hasattr(self, "_workspace_states") else None
        if gd_st is not None:
            if gd_st.bundle is not self._current_bundle:
                _patch_bundle(gd_st.bundle)
            if gd_st.preview_source == old_url:
                gd_st.preview_source = new_url
                gd_st.preview_cache_key = new_ckey
                gd_st.preview_ext = new_ext
                if new_dur > 0:
                    gd_st.preview_duration = new_dur
            for idx, cand in enumerate(gd_st.candidates):
                if (cand.source, cand.id) == old_key:
                    gd_st.candidates[idx] = refreshed
                    break

        for idx, cand in enumerate(self._candidates):
            if (cand.source, cand.id) == old_key:
                self._candidates[idx] = refreshed
                break

        if self._playing_source == old_url or (
            self._playing_track is not None and (self._playing_track.source, self._playing_track.id) == old_key
        ):
            self._playing_track = refreshed
            self._playing_source = new_url
            self._playing_cache_key = new_ckey
            self._playing_ext = new_ext
            if new_dur > 0:
                self._playing_duration = new_dur

        if self._preview_source == old_url:
            self._preview_source = new_url
            self._preview_cache_key = new_ckey
            self._preview_ext = new_ext
            if new_dur > 0:
                self._preview_duration = new_dur
                self.preview_total_label.setText(format_mmss_hundredths(new_dur))

        if cur_patched and self._current_bundle is not None:
            self._record_bundle_probed_qualities(self._current_bundle)
            self._populate_audio_source_switcher(self._current_bundle)
            self._refresh_quality_badge(self._current_bundle)

    def _refresh_preview_and_play(
        self,
        track: GDTrack,
        old_url: str,
        *,
        start_pos_sec: float = 0.0,
    ) -> bool:
        """Re-request fresh same-source track stream in background and seamlessly resume playback."""
        if self._is_closing or not hasattr(self.pipeline, "refresh_track_audio_for_preview"):
            return False
        self._preview_refreshing_url = True
        if self.audio_player.state != "stopped":
            self.audio_player.stop()
        self.status_label.setText(f"串流連結可能已過期，正在重新取得 {track.source_label} 曲目資料...")
        self._refresh_preview_transport_state()
        self._refresh_now_playing_bar()

        def _on_ok(refreshed: GDTrack) -> None:
            self._preview_refreshing_url = False
            if self._is_closing:
                return
            self._apply_refreshed_preview_track(old_url, track, refreshed)
            new_ckey = PreviewAudioCache.make_key(refreshed.source, refreshed.id, self.settings.gd_audio_br)
            new_ext = (refreshed.quality.extension if refreshed.quality and refreshed.quality.extension else ".flac")
            self.status_label.setText(f"已重新取得 {refreshed.source_label} 串流，繼續播放")
            self._start_preview_playback(
                refreshed.audio_url,
                cache_key=new_ckey,
                ext=new_ext,
                start_pos_sec=max(0.0, float(start_pos_sec)),
                reset_retries=False,
                skip_staleness_check=True,
            )

        def _on_err(msg: str) -> None:
            self._preview_refreshing_url = False
            if self._is_closing:
                return
            self._refresh_preview_transport_state()
            self._refresh_now_playing_bar()
            self.status_label.setText(msg)
            self.toast.show_toast(msg, level="error")

        self._workers.launch_preview_refresh(
            self.pipeline.refresh_track_audio_for_preview,
            track,
            br=self.settings.gd_audio_br,
            on_success=_on_ok,
            on_error=_on_err,
        )
        return True

    def _resume_paused_preview(self) -> None:
        """Resume paused playback, upgrading to local cache or refreshing stale remote stream URLs."""
        cur_src = self.audio_player.current_source
        if cur_src.lower().startswith(("http://", "https://")):
            cached_path = self.preview_cache.get(self._playing_cache_key) if self._playing_cache_key else None
            resume_pos = max(0.0, float(getattr(self, "_preview_position", 0.0)))
            if cached_path is not None:
                self.preview_cache.set_protected_path(cached_path)
                self.audio_player.play(str(cached_path), start_pos_sec=resume_pos)
                self._refresh_preview_transport_state()
                self._refresh_now_playing_bar()
                return
            if self._playing_source and self._is_preview_url_stale(self._playing_source):
                self._start_preview_playback(
                    self._playing_source,
                    cache_key=self._playing_cache_key,
                    ext=self._playing_ext,
                    start_pos_sec=resume_pos,
                )
                return
        self.audio_player.resume()

    def _start_preview_playback(
        self,
        source: str,
        *,
        cache_key: str = "",
        ext: str = ".flac",
        start_pos_sec: float = 0.0,
        reset_retries: bool = True,
        skip_staleness_check: bool = False,
    ) -> None:
        """Start the single global AudioPreviewPlayer, using 5-track LRU local cache or refreshing stale URLs."""
        clean_src = str(source or "").strip()
        if not clean_src:
            return
        self._workers.cancel_preview_refresh()
        self._preview_refreshing_url = False

        self._playing_source = clean_src
        self._playing_cache_key = cache_key
        self._playing_ext = ext or ".flac"
        self._playing_mode = self._effective_inspector_mode()
        self._playing_duration = self._preview_duration
        resolved_tr = self._resolve_preview_track(clean_src)
        self._playing_track = (
            resolved_tr
            if resolved_tr is not None
            else (
                self._current_bundle.selected_track
                if (self._current_bundle is not None and self._current_bundle.local_audio_path is None)
                else None
            )
        )
        title_txt = self.title_edit.text().strip()
        artist_txt = self.artist_edit.text().strip()
        if not title_txt and self._playing_track is not None:
            title_txt = self._playing_track.name
        if not artist_txt and self._playing_track is not None:
            artist_txt = self._playing_track.artist_str
        if not title_txt:
            title_txt = Path(clean_src).stem if not clean_src.startswith(("http://", "https://")) else "試聽曲目"
        self._playing_title = title_txt
        self._playing_artist = artist_txt
        self._playing_batch_idx = self._active_batch_idx if self._playing_mode == "batch" else None
        self._preview_last_start_pos = max(0.0, float(start_pos_sec or 0.0))
        if reset_retries:
            self._preview_stall_retries = 0
            self._preview_url_refresh_retries = 0

        self.audio_player.set_volume(self.preview_volume_slider.value() / 100.0)
        cached_path = self.preview_cache.get(cache_key) if cache_key else None
        if cached_path is not None:
            self.preview_cache.set_protected_path(cached_path)
            target = str(cached_path)
        else:
            if (
                not skip_staleness_check
                and clean_src.startswith(("http://", "https://"))
                and self._is_preview_url_stale(clean_src)
                and self._preview_url_refresh_retries < 1
                and self._playing_track is not None
            ):
                self._preview_url_refresh_retries += 1
                if self._refresh_preview_and_play(
                    self._playing_track,
                    clean_src,
                    start_pos_sec=self._preview_last_start_pos,
                ):
                    return
            self.preview_cache.set_protected_path(None)
            target = clean_src
            if cache_key and clean_src.startswith(("http://", "https://")):
                self.preview_cache.prefetch_async(
                    cache_key,
                    clean_src,
                    self._playing_ext,
                    self.pipeline.gd_client.download_audio,
                )

        if start_pos_sec > 0.0:
            self.audio_player.play(target, start_pos_sec=start_pos_sec)
        else:
            self.audio_player.play(target)
        self._refresh_preview_transport_state()
        self._refresh_now_playing_bar()

    def _refresh_now_playing_bar(self) -> None:
        wrap = getattr(self, "now_playing_wrap", None)
        if wrap is None:
            return
        state = self.audio_player.state
        active = bool(self._playing_source) and (
            state in ("playing", "paused", "loading") or getattr(self, "_preview_refreshing_url", False)
        )
        wrap.setVisible(active)
        sep = getattr(self, "_status_now_playing_sep", None)
        if sep is not None:
            sep.setVisible(active)
        if not active:
            self.now_playing_label_btn.set_running(False)
            return
        pal = self._palette
        is_playing = state == "playing"
        self.now_playing_toggle_btn.setIcon(
            make_icon("pause" if is_playing else "play", pal.accent if is_playing else pal.text, size=12)
        )
        self.now_playing_toggle_btn.setToolTip("暫停" if is_playing else "播放")
        rep_mode = str(getattr(self, "_preview_repeat", "off"))
        rep_icon = {"all": "repeat", "one": "repeat_one"}.get(rep_mode, "repeat_off")
        rep_col = pal.accent if rep_mode != "off" else pal.muted
        rep_tip = {"all": "循環模式：列表", "one": "循環模式：單曲"}.get(rep_mode, "循環模式：關閉")
        self.now_playing_repeat_btn.setChecked(rep_mode != "off")
        self.now_playing_repeat_btn.setIcon(make_icon(rep_icon, rep_col, size=13))
        self.now_playing_repeat_btn.setToolTip(rep_tip)
        title = (self._playing_title or "").strip()
        artist = (self._playing_artist or "").strip()
        full = f"{title} - {artist}" if (title and artist) else (title or artist)
        self.now_playing_label_btn.set_text_colors(normal_hex=pal.muted, hover_hex=pal.text)
        self.now_playing_label_btn.setText(full)
        self.now_playing_label_btn.set_running(is_playing)
        self.now_playing_label_btn.setToolTip(f"{full}\n定位目前曲目" if full else "定位目前曲目")

    def _toggle_global_now_playing(self) -> None:
        if not self._playing_source or getattr(self, "_preview_refreshing_url", False):
            return
        state = self.audio_player.state
        if state == "playing":
            self.audio_player.pause()
        elif state == "paused":
            self._resume_paused_preview()
        else:
            self._start_preview_playback(
                self._playing_source,
                cache_key=self._playing_cache_key,
                ext=self._playing_ext,
            )

    def _focus_now_playing_track(self) -> None:
        if not self._playing_source:
            return
        if self._inspector_hidden_by_user:
            self._inspector_hidden_by_user = False
            self.view_toggle_btn.setChecked(True)
            self._animate_inspector_visibility(True)
        target_mode = self._playing_mode if self._playing_mode in ("gd", "local", "batch") else ""
        if target_mode and self._mode != target_mode:
            self.set_mode(target_mode)
        if target_mode == "gd" and self._playing_track is not None:
            self._sync_candidate_table_selection(self._playing_track)
            if self._preview_source != self._playing_source:
                if not self._select_probed_counterpart(self._playing_track):
                    self._load_candidate_bundle(self._playing_track)
        elif target_mode == "batch" and self._playing_batch_idx is not None:
            if 0 <= self._playing_batch_idx < len(self._batch_items):
                self._active_batch_idx = self._playing_batch_idx
                self.batch_table.selectRow(self._playing_batch_idx)
                self._apply_batch_item_to_right_pane(self._batch_items[self._playing_batch_idx])

    def _seek_preview_relative(self, delta_sec: float) -> None:
        if not self._preview_source or self._preview_duration <= 0.0:
            return
        pending = getattr(self, "_pending_seek_target", None)
        cur_sec = float(pending) if pending is not None else float(getattr(self, "_preview_position", 0.0))
        max_pos = max(0.0, self._preview_duration - 0.1)
        target = round(max(0.0, min(max_pos, cur_sec + float(delta_sec))), 2)
        self._commit_preview_seek(target)

    def _commit_preview_seek(self, target_sec: float) -> None:
        if not self._preview_source:
            return
        dur = self._preview_duration
        clamped = max(0.0, min(dur, float(target_sec)) if dur > 0.0 else float(target_sec))
        clamped = round(clamped, 2)
        self._pending_seek_origin = float(getattr(self, "_preview_position", 0.0))
        self._preview_position = clamped
        self._pending_seek_target = clamped
        self._pending_seek_until = time.monotonic() + 1.5
        if dur > 0.0:
            ratio = max(0, min(1000, int(round((clamped / dur) * 1000))))
            self.preview_slider.blockSignals(True)
            self.preview_slider.setValue(ratio)
            self.preview_slider.blockSignals(False)
        self.preview_elapsed_label.setText(format_mmss_hundredths(clamped))
        if self._is_preview_showing_playing() and self.audio_player.state in ("playing", "paused"):
            # Upgrade active remote stream seamlessly to completed local cache on seek to avoid HTTP Range stalls
            if (
                self._playing_cache_key
                and self.audio_player.current_source.lower().startswith(("http://", "https://"))
            ):
                cached_path = self.preview_cache.get(self._playing_cache_key)
                if cached_path is not None:
                    self.preview_cache.set_protected_path(cached_path)
                    self.audio_player.play(str(cached_path), start_pos_sec=clamped)
                    return
            self.audio_player.seek(clamped)

    def _on_preview_stream_stalled(self, pos_sec: float) -> None:
        if self._is_closing:
            return
        src = self._playing_source or self._preview_source
        if not src:
            return
        cached_path = self.preview_cache.get(self._playing_cache_key) if self._playing_cache_key else None
        if cached_path is not None and self.audio_player.current_source != str(cached_path):
            self._start_preview_playback(
                src,
                cache_key=self._playing_cache_key,
                ext=self._playing_ext,
                start_pos_sec=max(0.0, float(pos_sec)),
                reset_retries=False,
                skip_staleness_check=True,
            )
            return
        if src.startswith(("http://", "https://")) and self._preview_url_refresh_retries < 1:
            track = self._resolve_preview_track(src)
            if track is not None:
                self._preview_url_refresh_retries += 1
                if self._refresh_preview_and_play(track, src, start_pos_sec=max(0.0, float(pos_sec))):
                    return
        if self._preview_stall_retries < 1:
            self._preview_stall_retries += 1
            self._start_preview_playback(
                src,
                cache_key=self._playing_cache_key,
                ext=self._playing_ext,
                start_pos_sec=max(0.0, float(pos_sec)),
                reset_retries=False,
                skip_staleness_check=True,
            )
            return
        self.status_label.setText("試聽串流中斷，請重新點擊播放")
        self.toast.show_toast("試聽串流中斷，請再點播放或切換音源", level="warning")

    def _on_preview_playback_ended(self) -> None:
        if self._is_closing:
            return
        rep = str(getattr(self, "_preview_repeat", "off"))
        active_src = self._playing_source or self._preview_source
        if rep == "one" and active_src:
            self._start_preview_playback(
                active_src,
                cache_key=self._playing_cache_key or self._preview_cache_key,
                ext=self._playing_ext or self._preview_ext,
            )
            return
        eff_mode = self._playing_mode or self._effective_inspector_mode()
        rows = self._visible_playable_rows(eff_mode)
        if len(rows) < 2:
            return
        is_album_mode = (
            eff_mode == "gd"
            and hasattr(self, "search_mode_bar")
            and self.search_mode_bar.current_mode == "album"
        )
        if rep == "all" or getattr(self, "_preview_shuffle", False) or is_album_mode:
            if rep != "all" and not getattr(self, "_preview_shuffle", False):
                cur = self.candidate_table.currentRow() if eff_mode in ("gd", "local") else self.batch_table.currentRow()
                if cur in rows and rows.index(cur) == len(rows) - 1:
                    return
            self._step_preview_track(1, autoplay=True, mode_override=eff_mode)

    def _update_preview_source(
        self,
        source: str,
        duration_sec: float | None = None,
        *,
        cache_key: str = "",
        ext: str = ".flac",
        stop_playback: bool = False,
    ) -> None:
        clean_src = source.strip()
        if stop_playback:
            self._workers.cancel_preview_refresh()
            self._preview_refreshing_url = False
        if stop_playback and self.audio_player.state != "stopped":
            self._playing_source = ""
            self._playing_cache_key = ""
            self.preview_cache.set_protected_path(None)
            self.audio_player.stop()

        self._preview_source = clean_src
        self._preview_cache_key = cache_key
        self._preview_ext = ext or ".flac"
        if clean_src.startswith(("http://", "https://")):
            self._mark_preview_url_fresh(clean_src, force=False)

        if (
            clean_src
            and self._playing_source == clean_src
            and self.audio_player.state != "stopped"
        ):
            if duration_sec and duration_sec > 0:
                self._preview_duration = float(duration_sec)
            elif self._playing_duration > 0:
                self._preview_duration = self._playing_duration
            self.preview_total_label.setText(format_mmss_hundredths(self._preview_duration))
            if self._preview_duration > 0 and self._preview_position > 0:
                ratio = max(0, min(1000, int(round((self._preview_position / self._preview_duration) * 1000))))
                self.preview_slider.blockSignals(True)
                self.preview_slider.setValue(ratio)
                self.preview_slider.blockSignals(False)
                self.preview_elapsed_label.setText(format_mmss_hundredths(self._preview_position))
            self._sync_copy_url_visibility()
            self._refresh_preview_transport_state()
            return

        self._preview_duration = float(duration_sec) if duration_sec and duration_sec > 0 else 0.0
        self._reset_preview_controls(has_src=bool(self._preview_source))
        self._sync_copy_url_visibility()

    def _reset_preview_controls(self, *, has_src: bool) -> None:
        if self._is_preview_showing_playing():
            self._preview_position = 0.0
        self._pending_seek_origin = 0.0
        self._pending_seek_target = None
        self._pending_seek_until = 0.0
        self.preview_slider.blockSignals(True)
        self.preview_slider.setValue(0)
        self.preview_slider.blockSignals(False)
        self.preview_elapsed_label.setText(format_mmss_hundredths(0.0))
        self.preview_total_label.setText(format_mmss_hundredths(self._preview_duration))
        self._refresh_preview_transport_state()
        if not has_src and not self._visible_playable_rows():
            self.preview_play_btn.setEnabled(False)

    def _toggle_preview_play(self) -> None:
        if not self._preview_source:
            rows = self._visible_playable_rows()
            if rows and self._effective_inspector_mode() in ("gd", "local"):
                self._step_preview_track(0, autoplay=True)
            return
        if self._is_preview_showing_playing():
            if getattr(self, "_preview_refreshing_url", False):
                return
            state = self.audio_player.state
            if state == "playing":
                self.audio_player.pause()
                return
            if state == "paused":
                self._resume_paused_preview()
                return
        self._start_preview_playback(
            self._preview_source,
            cache_key=self._preview_cache_key,
            ext=self._preview_ext,
        )

    def _on_preview_state_changed(self, state: str) -> None:
        if state == "stopped":
            self.preview_cache.set_protected_path(None)
        self._refresh_now_playing_bar()
        if not self._is_preview_showing_playing():
            self._refresh_preview_transport_state()
            return
        if state in ("playing", "paused") or getattr(self, "_preview_refreshing_url", False):
            self._refresh_preview_transport_state()
        else:
            self._reset_preview_controls(has_src=bool(self._preview_source))
            self._highlight_lyric_line(None)

    def _on_preview_position_changed(self, pos_sec: float, dur_sec: float) -> None:
        if dur_sec > 0:
            self._playing_duration = dur_sec
        if not self._is_preview_showing_playing():
            return
        if dur_sec > 0:
            self._preview_duration = dur_sec
        dur = self._preview_duration
        self.preview_total_label.setText(format_mmss_hundredths(dur))

        pending = getattr(self, "_pending_seek_target", None)
        if pending is not None:
            origin = float(getattr(self, "_pending_seek_origin", 0.0))
            dist_target = abs(pos_sec - pending)
            jump_span = abs(pending - origin)
            settled = (dist_target <= 0.35) or (dist_target <= 1.0 and jump_span > 1.5)
            if settled or time.monotonic() >= getattr(self, "_pending_seek_until", 0.0):
                self._pending_seek_target = None
                self._pending_seek_origin = 0.0
                self._pending_seek_until = 0.0
            else:
                return

        self._preview_position = max(0.0, float(pos_sec))
        if not self._slider_dragging and dur > 0:
            ratio = max(0, min(1000, int(round((pos_sec / dur) * 1000))))
            self.preview_slider.blockSignals(True)
            self.preview_slider.setValue(ratio)
            self.preview_slider.blockSignals(False)
            self.preview_elapsed_label.setText(format_mmss_hundredths(pos_sec))
        if self.audio_player.state == "playing" and self.settings.lyrics_style not in (
            LyricsStyle.PLAIN_TEXT,
            LyricsStyle.NONE,
        ):
            lview = getattr(self, "lyrics_view", None)
            if lview is not None and lview.view_mode == "preview":
                lview.set_playback_position(pos_sec)
            if self._lyric_ts_cache is None:
                self._lyric_ts_cache = parse_lyric_timestamps(self.lyrics_edit.toPlainText())
            self._highlight_lyric_line(find_active_lyric_line_from_index(self._lyric_ts_cache, pos_sec))

    def _on_lyrics_preview_seek(self, pos_sec: float) -> None:
        if self._preview_source and self._is_preview_showing_playing() and self.audio_player.state in ("playing", "paused"):
            self._commit_preview_seek(pos_sec)

    def _highlight_lyric_line(self, line_idx: int | None) -> None:
        if line_idx == self._last_highlighted_line:
            return
        self._last_highlighted_line = line_idx
        if line_idx is None:
            self.lyrics_edit.setExtraSelections([])
            return

        # Use logical block index (`findBlockByNumber`) so soft-wrapped long lines never drift
        block = self.lyrics_edit.document().findBlockByNumber(line_idx)
        if not block.isValid():
            self.lyrics_edit.setExtraSelections([])
            return

        bg, fg = lyric_highlight_colors(is_dark=self._is_dark, accent_hex=self._current_accent)
        sel = QTextEdit.ExtraSelection()
        fmt = QTextCharFormat()
        fmt.setBackground(bg)
        fmt.setForeground(fg)
        fmt.setProperty(QTextCharFormat.Property.FullWidthSelection, True)
        sel.format = fmt
        cursor = QTextCursor(block)
        sel.cursor = cursor
        self.lyrics_edit.setExtraSelections([sel])
        # Never auto-scroll raw_editor during playback or mode switches so users can scroll & edit freely.

    def _on_preview_slider_pressed(self) -> None:
        self._slider_dragging = True

    def _on_preview_slider_moved(self, value: int) -> None:
        if self._preview_duration > 0:
            target = round((value / 1000.0) * self._preview_duration, 2)
            self.preview_elapsed_label.setText(format_mmss_hundredths(target))

    def _on_preview_slider_released(self) -> None:
        self._slider_dragging = False
        if self._preview_duration > 0:
            target = round((self.preview_slider.value() / 1000.0) * self._preview_duration, 2)
            self._commit_preview_seek(target)

    def _on_preview_error(self, msg: str) -> None:
        if not any(kw in msg for kw in ("不支援 Windows 內建試聽", "找不到可用的音訊輸出裝置")):
            src = self._playing_source or self._preview_source
            if src.startswith(("http://", "https://")) and self._preview_url_refresh_retries < 1:
                track = self._resolve_preview_track(src)
                if track is not None:
                    self._preview_url_refresh_retries += 1
                    resume_pos = self._preview_position if self._preview_position > 0.0 else self._preview_last_start_pos
                    if self._refresh_preview_and_play(track, src, start_pos_sec=resume_pos):
                        return
        self.status_label.setText(msg)
        self.toast.show_toast(msg, level="error")

    def _copy_preview_url(self) -> None:
        if self._preview_source.startswith(("http://", "https://")):
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(self._preview_source)
            self.status_label.setText("已複製試聽連結（含時效性，可貼到瀏覽器或 VLC）")
            self.toast.show_toast("已複製試聽連結", level="info")

    # --- Cover & Lyrics ---

    def _on_volume_slider_changed(self, value: int) -> None:
        if value > 0:
            self._last_nonzero_volume = value
        self.audio_player.set_volume(value / 100.0)
        self._update_volume_icon()

    def _toggle_preview_mute(self) -> None:
        cur = self.preview_volume_slider.value()
        if cur > 0:
            self._last_nonzero_volume = cur
            self.preview_volume_slider.setValue(0)
        else:
            self.preview_volume_slider.setValue(max(20, self._last_nonzero_volume))

    def _update_volume_icon(self) -> None:
        val = self.preview_volume_slider.value()
        icon_name = "volume_mute" if val <= 0 else ("volume_low" if val < 50 else "volume_high")
        col = self._palette.muted if val <= 0 else self._palette.text
        self.preview_mute_btn.setIcon(make_icon(icon_name, col, size=15))

    def _update_more_tags_icon(self) -> None:
        expanded = self.more_tags_btn.isChecked()
        icon_name = "chevron_down" if expanded else "chevron_right"
        col = self._palette.accent if expanded else self._palette.muted
        self.more_tags_btn.setIcon(make_icon(icon_name, col, size=12))

    def _toggle_more_tags(self, _checked: bool = False, *, animate: bool | None = None) -> None:
        if self._more_tags_anim is not None:
            self._more_tags_anim.stop()
            self._more_tags_anim = None

        show = not self.more_tags_widget.isVisible()
        self.more_tags_btn.setChecked(show)
        self._update_more_tags_icon()

        if not self._should_animate(animate):
            self.more_tags_widget.setMaximumHeight(16777215)
            self.more_tags_widget.setVisible(show)
            return

        anim = QVariantAnimation(self)
        anim.setDuration(160)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        if show:
            self.more_tags_widget.setMaximumHeight(0)
            self.more_tags_widget.setVisible(True)
            target_h = max(1, self.more_tags_widget.sizeHint().height())
            anim.setStartValue(0)
            anim.setEndValue(target_h)

            def _on_expand_done() -> None:
                if self._more_tags_anim is anim:
                    self._more_tags_anim = None
                self.more_tags_widget.setMaximumHeight(16777215)

            anim.finished.connect(_on_expand_done)
        else:
            start_h = max(0, self.more_tags_widget.height())
            anim.setStartValue(start_h)
            anim.setEndValue(0)

            def _on_collapse_done() -> None:
                if self._more_tags_anim is anim:
                    self._more_tags_anim = None
                self.more_tags_widget.setVisible(False)
                self.more_tags_widget.setMaximumHeight(16777215)

            anim.finished.connect(_on_collapse_done)

        anim.valueChanged.connect(lambda val: self.more_tags_widget.setMaximumHeight(max(0, int(val))))
        self._more_tags_anim = anim
        anim.start()

    def _set_cover_candidates(self, candidates: list[CoverArt], active_cover: CoverArt | None = None) -> None:
        """Register ordered cover candidates (NetEase first) and display `active_cover` (or index 0)."""
        clean: list[CoverArt] = []
        seen_data: set[bytes] = set()
        for c in candidates:
            if c is None or not c.data:
                continue
            if c.data not in seen_data:
                seen_data.add(c.data)
                clean.append(c)
        if active_cover is not None and active_cover.data and active_cover.data not in seen_data:
            clean.insert(0, active_cover)
        self._cover_candidates = clean
        idx = -1
        if clean:
            idx = 0
            if active_cover is not None:
                for i, c in enumerate(clean):
                    if c is active_cover or c.data == active_cover.data:
                        idx = i
                        break
        self._active_cover_idx = idx
        chosen = clean[idx] if 0 <= idx < len(clean) else None
        self._set_cover(chosen, preserve_candidates=True)

    def _apply_custom_cover(self, cover: CoverArt) -> None:
        """Apply a user-picked or dropped cover tagged as '自訂' while preserving other candidates for switching."""
        if not cover.source_label:
            cover.source_label = "自訂"
        else:
            cover.source_label = "自訂"
        rest = [c for c in self._cover_candidates if c.source_label != "自訂" and c.data != cover.data]
        self._cover_candidates = [cover] + rest
        self._active_cover_idx = 0
        if self._current_bundle is not None:
            self._current_bundle.cover = cover
            self._current_bundle.cover_candidates = list(self._cover_candidates)
        self._set_cover(cover, preserve_candidates=True)
        self._on_editor_field_changed()

    def _step_cover_candidate(self, delta: int) -> None:
        """Cycle through available cover sources (NetEase, iTunes, GD fallback, Custom) and sync to export."""
        total = len(self._cover_candidates)
        if total < 2:
            return
        cur = self._active_cover_idx if 0 <= self._active_cover_idx < total else 0
        nxt = (cur + delta) % total
        self._active_cover_idx = nxt
        chosen = self._cover_candidates[nxt]
        if self._current_bundle is not None:
            self._current_bundle.cover = chosen
        self._set_cover(chosen, preserve_candidates=True)
        self._on_editor_field_changed()

    def _has_selected_track_for_cover(self) -> bool:
        """Return True when an active song is selected in the inspector and eligible for cover replacement."""
        if self._current_bundle is not None:
            return True
        eff_mode = self._effective_inspector_mode()
        if eff_mode == "local" and self._local_audio_path is not None:
            return True
        if (
            eff_mode == "batch"
            and self._active_batch_idx is not None
            and 0 <= self._active_batch_idx < len(self._batch_items)
        ):
            return True
        return False

    def _refresh_cover_controls(self) -> None:
        badge = getattr(self, "cover_source_badge", None)
        prev_btn = getattr(self, "cover_prev_btn", None)
        next_btn = getattr(self, "cover_next_btn", None)
        replace_btn = getattr(self, "replace_cover_btn", None)
        total = len(self._cover_candidates)
        has_cover = self._current_cover is not None
        can_replace = self._has_selected_track_for_cover()
        if replace_btn is not None:
            replace_btn.setEnabled(can_replace)
        if hasattr(self, "cover_label"):
            if has_cover:
                self.cover_label.setToolTip("點擊放大 · 拖放換圖" if can_replace else "點擊放大")
            else:
                self.cover_label.setToolTip("拖放圖片換封面" if can_replace else "")
        if badge is not None:
            if has_cover:
                src_lbl = (self._current_cover.source_label or "").strip() or "封面"
                if total >= 2 and 0 <= self._active_cover_idx < total:
                    badge.setText(f"{src_lbl} {self._active_cover_idx + 1}/{total}")
                else:
                    badge.setText(src_lbl)
                badge.setVisible(True)
            else:
                badge.setText("")
                badge.setVisible(False)
        can_switch = total >= 2
        pal = self._palette
        col = pal.text if can_switch else pal.text_tertiary
        if prev_btn is not None:
            prev_btn.setEnabled(can_switch)
            prev_btn.setIcon(make_icon("chevron_left", col, size=13))
        if next_btn is not None:
            next_btn.setEnabled(can_switch)
            next_btn.setIcon(make_icon("chevron_right", col, size=13))

    def _set_cover(self, cover: CoverArt | None, *, preserve_candidates: bool = False) -> None:
        if not preserve_candidates:
            self._cover_candidates = [cover] if cover is not None else []
            self._active_cover_idx = 0 if cover is not None else -1
        self._current_cover = cover
        has_valid = False
        if cover is None:
            self.cover_label.setPixmap(QPixmap())
            self.cover_label.setText("尚無封面")
            self.cover_dim_label.setText("—")
            self.cover_label.setCursor(Qt.CursorShape.ArrowCursor)
        else:
            rendered = QPixmap()
            try:
                rendered = render_hidpi_cover_pixmap(
                    cover.data,
                    logical_size=max(32, self.cover_label.width()),
                    radius=12.0,
                    widget=self.cover_label,
                )
            except Exception:
                rendered = QPixmap()
            if not rendered.isNull():
                self.cover_label.setPixmap(rendered)
                self.cover_label.setText("")
                fmt = cover.mime.split("/")[-1].upper()
                self.cover_dim_label.setText(f"{cover.width}×{cover.height} {fmt}")
                self.cover_label.setCursor(Qt.CursorShape.PointingHandCursor)
                has_valid = True
            else:
                self.cover_label.setText("封面載入失敗")
                self.cover_dim_label.setText("—")
                self.cover_label.setCursor(Qt.CursorShape.ArrowCursor)

        self.save_cover_btn.setEnabled(has_valid)
        self._set_widget_prop(self.cover_label, "hasCover", "true" if has_valid else "false")
        self._refresh_cover_controls()
        if self.settings.adaptive_accent:
            self._schedule_adaptive_theme()
        self._refresh_tag_diff()

    def _open_cover_lightbox(self) -> None:
        if self._current_cover is None:
            return
        from .dialogs import CoverLightboxDialog

        CoverLightboxDialog(
            self._current_cover,
            self._palette,
            on_download=self._save_cover_to_file,
            on_replace=self._pick_local_cover,
            parent=self,
        ).exec()

    def _save_cover_to_file(self) -> None:
        if self._current_cover is None:
            return
        mime = self._current_cover.mime.lower()
        ext = ".png" if "png" in mime else (".webp" if "webp" in mime else ".jpg")
        stem = sanitize_filename(
            f"{self.artist_edit.text().strip()} - {self.title_edit.text().strip()}".strip(" -") or "cover"
        )
        out_dir = Path(self.settings.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "下載專輯封面",
            str(out_dir / f"{stem}{ext}"),
            "圖片檔案 (*.jpg *.jpeg *.png *.webp);;所有檔案 (*.*)",
        )
        if not chosen:
            return
        dest = Path(chosen)
        dest.write_bytes(self._current_cover.data)
        self.status_label.setText(f"已下載封面：{dest.name}")
        self.toast.show_toast(f"已下載封面：{dest.name}", level="success")

    def _save_lyrics_to_file(self) -> None:
        text = self.lyrics_edit.toPlainText().strip()
        if not text:
            return
        ext = ".txt" if self.settings.lyrics_style == LyricsStyle.PLAIN_TEXT else ".lrc"
        stem = sanitize_filename(
            f"{self.artist_edit.text().strip()} - {self.title_edit.text().strip()}".strip(" -") or "lyrics"
        )
        out_dir = Path(self.settings.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "下載歌詞檔案",
            str(out_dir / f"{stem}{ext}"),
            "LRC 歌詞 (*.lrc);;純文字 (*.txt);;所有檔案 (*.*)",
        )
        if not chosen:
            return
        dest = Path(chosen)
        dest.write_text(text + "\n", encoding="utf-8")
        self.status_label.setText(f"已下載歌詞：{dest.name}")
        self.toast.show_toast(f"已下載歌詞：{dest.name}", level="success")

    def _pick_local_cover(self) -> None:
        if not self._has_selected_track_for_cover():
            return
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "選擇封面圖片",
            "",
            "圖片檔案 (*.jpg *.jpeg *.png *.webp *.bmp)",
        )
        if not chosen:
            return
        try:
            cover = load_cover_from_file(Path(chosen))
            self._apply_custom_cover(cover)
            self._on_editor_field_changed()
            self.status_label.setText(f"已更換本地封面 ({cover.width}×{cover.height})")
            self.toast.show_toast("已套用新封面", level="success")
        except Exception as exc:
            QMessageBox.warning(self, "讀取封面失敗", str(exc))

    def _clear_lyrics(self) -> None:
        """Clear current lyrics so exported audio embeds no lyrics tag or sidecar .lrc."""
        self._lyrics_cleared = True
        self._suppress_editor_sync = True
        self._raw_lyric_offset_ms = 0
        self._highlight_lyric_line(None)
        if hasattr(self, "lyrics_view"):
            self.lyrics_view.set_lyrics("")
        else:
            self.lyrics_edit.setPlainText("")
        self._suppress_editor_sync = False
        self._invalidate_lyric_ts_cache()
        self._update_lyric_type_badge(None)
        self._sync_lyrics_action_buttons()
        self._sync_offset_controls()
        self._refresh_tag_diff()
        if self._effective_inspector_mode() == "batch":
            self._sync_right_pane_to_active_batch_item(mark_user_edit=True)
        self.status_label.setText("已清除歌詞，輸出將不內嵌歌詞")
        self.toast.show_toast("已清除歌詞（輸出不內嵌）", level="info")

    def _update_lyric_type_badge(self, cand: LyricResult | None) -> None:
        if self.settings.lyrics_style == LyricsStyle.NONE or getattr(self, "_lyrics_cleared", False):
            text, state = "無歌詞", "neutral"
        elif cand is None:
            text, state = "尚無歌詞", "neutral"
        elif cand.is_verbatim:
            if cand.aligned_from:
                text, state = "逐字 · 交叉對齊", "restored"
            elif cand.censor_count == 0 and cand.uncensored_from:
                text, state = "逐字 · 已還原*", "restored"
            elif cand.censor_count == 0:
                text, state = "逐字原文", "verbatim"
            else:
                text, state = f"逐字 · 含*遮蔽({cand.censor_count})", "censored"
        elif cand.censor_count > 0:
            text, state = f"逐行 · 含*遮蔽({cand.censor_count})", "censored"
        else:
            text, state = "逐行原文", "line"

        self.lyric_type_badge.setText(text)
        self._set_widget_prop(self.lyric_type_badge, "lyricState", state)

    def _populate_lyric_candidates(self, candidates: list[LyricResult], selected: LyricResult | None) -> None:
        self._lyrics_cleared = False
        self.lyric_combo.blockSignals(True)
        self.lyric_combo.clear()
        for cand in candidates:
            self.lyric_combo.addItem(cand.display_label(), cand)
        if selected is not None:
            for idx in range(self.lyric_combo.count()):
                if self.lyric_combo.itemData(idx) is selected:
                    self.lyric_combo.setCurrentIndex(idx)
                    break
        self.lyric_combo.blockSignals(False)

        self._raw_lyric_offset_ms = 0
        self._update_lyric_type_badge(selected)
        self._highlight_lyric_line(None)
        lyr_text = (
            ""
            if self.settings.lyrics_style == LyricsStyle.NONE
            else (selected.text if selected is not None else "")
        )
        if hasattr(self, "lyrics_view"):
            self.lyrics_view.set_lyrics(lyr_text)
        else:
            self.lyrics_edit.setPlainText(lyr_text)
        self._sync_lyrics_action_buttons()
        self._sync_offset_controls()

    def _on_lyric_candidate_changed(self, index: int) -> None:
        cand = self.lyric_combo.itemData(index)
        if isinstance(cand, LyricResult):
            self._lyrics_cleared = False
            self._suppress_editor_sync = True
            self._raw_lyric_offset_ms = 0
            self._update_lyric_type_badge(cand)
            self._highlight_lyric_line(None)
            lyr_text = "" if self.settings.lyrics_style == LyricsStyle.NONE else cand.text
            if hasattr(self, "lyrics_view"):
                self.lyrics_view.set_lyrics(lyr_text)
            else:
                self.lyrics_edit.setPlainText(lyr_text)
            if self._current_bundle is not None:
                self._current_bundle.lyrics = cand
            self._suppress_editor_sync = False
            self._sync_lyrics_action_buttons()
            self._sync_offset_controls()
            self._refresh_tag_diff()
            if self._mode == "batch":
                self._sync_right_pane_to_active_batch_item()

    def _sync_offset_controls(self) -> None:
        show_offset = self.settings.lyrics_style not in (LyricsStyle.PLAIN_TEXT, LyricsStyle.NONE)
        has_text = bool(self.lyrics_edit.toPlainText().strip())
        active = self.lyric_combo.currentData()
        offset_ms = active.offset_ms if isinstance(active, LyricResult) else self._raw_lyric_offset_ms
        target_sec = 0.0 if offset_ms == 0 else round(offset_ms / 1000.0, 1)
        self.lyric_offset_spin.blockSignals(True)
        self.lyric_offset_spin.setValue(target_sec)
        self.lyric_offset_spin.blockSignals(False)
        self.lyric_offset_spin.setVisible(show_offset)
        self.lyric_offset_spin.setEnabled(show_offset and has_text)

    def _on_lyric_offset_changed(self, value_sec: float) -> None:
        if self.settings.lyrics_style in (LyricsStyle.PLAIN_TEXT, LyricsStyle.NONE):
            return
        target_ms = int(round(value_sec * 1000.0))
        active = self.lyric_combo.currentData()
        current_ms = active.offset_ms if isinstance(active, LyricResult) else self._raw_lyric_offset_ms
        delta_ms = target_ms - current_ms
        if delta_ms == 0:
            return
        self._shift_active_lyrics(delta_ms)

    def _shift_active_lyrics(self, delta_ms: int, *, reset: bool = False) -> None:
        if self.settings.lyrics_style in (LyricsStyle.PLAIN_TEXT, LyricsStyle.NONE):
            return
        active = self.lyric_combo.currentData()
        if isinstance(active, LyricResult):
            actual_delta = (-active.offset_ms) if reset else delta_ms
            if actual_delta == 0:
                return
            active.offset_ms += actual_delta
            if active.raw_lyrics is not None:
                active.raw_lyrics = shift_lddc_lyrics(active.raw_lyrics, actual_delta)
            if active.raw_text:
                active.raw_text = shift_lrc_timestamps(active.raw_text, actual_delta)
            title = self.title_edit.text().strip()
            artist = self.artist_edit.text().strip()
            album = self.album_edit.text().strip()
            if active.raw_lyrics is not None or active.raw_text:
                active.text = reformat_lyric_result(
                    active,
                    style=self.settings.lyrics_style,
                    ms_digits=self.settings.lrc_ms_digits,
                    title=title,
                    artist=artist,
                    album=album,
                    include_translation=self.settings.include_translation_lyrics,
                )
            else:
                active.text = shift_lrc_timestamps(active.text, actual_delta)

            self._suppress_editor_sync = True
            self._highlight_lyric_line(None)
            self.lyrics_edit.setPlainText(active.text)
            self._suppress_editor_sync = False
        else:
            actual_delta = (-self._raw_lyric_offset_ms) if reset else delta_ms
            if actual_delta == 0:
                return
            cur_text = self.lyrics_edit.toPlainText()
            if not cur_text.strip():
                return
            self._raw_lyric_offset_ms += actual_delta
            self._suppress_editor_sync = True
            self._highlight_lyric_line(None)
            self.lyrics_edit.setPlainText(shift_lrc_timestamps(cur_text, actual_delta))
            self._suppress_editor_sync = False

        self._sync_offset_controls()
        if self._mode == "batch":
            self._sync_right_pane_to_active_batch_item(mark_user_edit=True)

    def _reformat_bundle_candidates(self, bundle: TrackBundle, title: str, artist: str, album: str) -> None:
        for cand in bundle.lyric_candidates:
            if cand.raw_lyrics is None and not cand.raw_text:
                cand.raw_text = cand.text
            cand.text = reformat_lyric_result(
                cand,
                style=self.settings.lyrics_style,
                ms_digits=self.settings.lrc_ms_digits,
                title=title,
                artist=artist,
                album=album,
                include_translation=self.settings.include_translation_lyrics,
            )

    def _reformat_current_candidates(self) -> None:
        title = self.title_edit.text().strip()
        artist = self.artist_edit.text().strip()
        album = self.album_edit.text().strip()

        if self._current_bundle is not None and self._current_bundle.lyric_candidates:
            self._reformat_bundle_candidates(self._current_bundle, title, artist, album)
            active = self.lyric_combo.currentData()
            if isinstance(active, LyricResult):
                self._suppress_editor_sync = True
                if hasattr(self, "lyrics_view"):
                    self.lyrics_view.set_lyrics(active.text)
                else:
                    self.lyrics_edit.setPlainText(active.text)
                self._suppress_editor_sync = False
                if self._mode == "batch":
                    self._sync_right_pane_to_active_batch_item()
        elif self.settings.lyrics_style == LyricsStyle.NONE:
            self._suppress_editor_sync = True
            if hasattr(self, "lyrics_view"):
                self.lyrics_view.set_lyrics("")
            else:
                self.lyrics_edit.setPlainText("")
            self._suppress_editor_sync = False

        for item in self._batch_items:
            if item.bundle is None or item.bundle is self._current_bundle:
                continue
            old_text = item.bundle.lyrics.text if item.bundle.lyrics is not None else ""
            self._reformat_bundle_candidates(
                item.bundle,
                item.edited_title or item.bundle.selected_track.name,
                item.edited_artist or item.bundle.selected_track.artist_str,
                item.edited_album or item.bundle.selected_track.album,
            )
            if item.bundle.lyrics is not None and (not item.edited_lyrics or item.edited_lyrics == old_text):
                item.edited_lyrics = item.bundle.lyrics.text

    def _apply_lyrics_style_transition(self, prev_style: LyricsStyle) -> None:
        """Synchronize displayed lyrics, badge, buttons, and auto-fetch after any LyricsStyle change."""
        style = self.settings.lyrics_style
        self._lyrics_cleared = False
        self._reformat_current_candidates()
        active_cand = self.lyric_combo.currentData()
        self._update_lyric_type_badge(active_cand if isinstance(active_cand, LyricResult) else None)
        self._sync_lyrics_action_buttons()
        self._sync_offset_controls()
        self._refresh_tag_diff()
        if style in (LyricsStyle.PLAIN_TEXT, LyricsStyle.NONE):
            self._highlight_lyric_line(None)
        elif (
            prev_style == LyricsStyle.NONE
            and self._current_bundle is not None
            and not self._current_bundle.lyric_candidates
            and self.title_edit.text().strip()
            and not self._workers.is_foreground_busy()
        ):
            self._refetch_lyrics()

    def _on_lyric_style_changed(self, index: int) -> None:
        style = self.lyric_style_combo.itemData(index)
        if isinstance(style, LyricsStyle) and style != self.settings.lyrics_style:
            prev_style = self.settings.lyrics_style
            self._save_persisted_settings(lyrics_style=style)
            self.pipeline.update_settings(self.settings)
            self._apply_lyrics_style_transition(prev_style)

    def _refetch_lyrics(self) -> None:
        if self.settings.lyrics_style == LyricsStyle.NONE:
            self.toast.show_toast("目前格式為「無歌詞」，請先切換歌詞格式", level="info")
            return
        title = self.title_edit.text().strip()
        if not title:
            return
        artists = [a.strip() for a in self.artist_edit.text().split("/") if a.strip()]
        album = self.album_edit.text().strip()
        duration = None
        gd_track = None
        if self._current_bundle is not None:
            gd_track = self._current_bundle.selected_track
            if self._current_bundle.local_quality and self._current_bundle.local_quality.duration_sec:
                duration = self._current_bundle.local_quality.duration_sec
            elif gd_track.quality and gd_track.quality.duration_sec:
                duration = gd_track.quality.duration_sec

        target_mode = self._mode
        target_batch_idx = self._active_batch_idx if target_mode == "batch" else None
        target_bundle = self._current_bundle
        self._launch_worker(
            self.pipeline.refetch_lyrics,
            title,
            artists,
            album,
            duration,
            gd_track,
            on_success=lambda res, m=target_mode, bidx=target_batch_idx, bnd=target_bundle: self._on_lyrics_refetched(
                res, target_mode=m, target_batch_idx=bidx, target_bundle=bnd
            ),
            status_text="正在重新抓取逐字原文歌詞...",
            use_cancel_callback=True,
        )

    def _on_lyrics_refetched(
        self,
        result: tuple[LyricResult | None, list[LyricResult]],
        *,
        target_mode: str | None = None,
        target_batch_idx: int | None = None,
        target_bundle: TrackBundle | None = None,
    ) -> None:
        best, all_cands = result
        if target_bundle is not None:
            target_bundle.lyrics = best
            target_bundle.lyric_candidates = all_cands

        mode = target_mode or self._mode
        if mode != self._mode or (mode == "batch" and target_batch_idx != self._active_batch_idx):
            # User switched away mid-refetch: update the original mode's snapshot or batch item silently
            if mode == "batch" and target_batch_idx is not None and 0 <= target_batch_idx < len(self._batch_items):
                it = self._batch_items[target_batch_idx]
                it.edited_lyrics = best.text if best is not None else ""
                if it.bundle is None:
                    it.has_user_edits = True
                self._refresh_batch_row(target_batch_idx, it)
            elif mode in self._workspace_states:
                st = self._workspace_states[mode]
                st.lyric_candidates = list(all_cands)
                st.active_lyric_idx = (
                    all_cands.index(best) if best is not None and best in all_cands else (0 if all_cands else -1)
                )
                st.lyrics = best.text if best is not None else ""
                st.raw_lyric_offset_ms = 0
            self.status_label.setText(f"已更新歌詞：{best.display_label()}" if best is not None else "找不到可用歌詞")
            return

        if self._current_bundle is not None and target_bundle is None:
            self._current_bundle.lyrics = best
            self._current_bundle.lyric_candidates = all_cands
        self._suppress_editor_sync = True
        self._populate_lyric_candidates(all_cands, best)
        self._suppress_editor_sync = False
        if self._mode == "batch":
            self._sync_right_pane_to_active_batch_item(mark_user_edit=True)
        self.status_label.setText(f"已更新歌詞：{best.display_label()}" if best is not None else "找不到可用歌詞")
