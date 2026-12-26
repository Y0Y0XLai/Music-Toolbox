"""Persistent download queue controller with concurrent mutation guards."""

from __future__ import annotations

from pathlib import Path
from datetime import datetime
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QTableWidgetItem

from ..formatting import format_bytes, format_eta, format_speed
from ..models import CoverArt, GDQueueItem, GDTrack, LyricsStyle, TrackBundle
from ..pipeline import MusicPipeline
from ..preview_cache import PreviewAudioCache
from ..task_store import save_task_queue
from .icons import make_icon
from .theme import accent_fg_hex
from .widgets import (
    ROLE_ICON_COLOR,
    ROLE_ICON_NAME,
    ROLE_PRIMARY,
    ROLE_PRIMARY_COLOR,
    ROLE_PROGRESS,
    ROLE_SUBTITLE,
    ROLE_TASK_STATE,
    StyledMenu,
)


def _queue_item_state(item: GDQueueItem) -> str:
    if item.status.startswith("已完成"):
        return "done"
    if item.status.startswith("已跳過"):
        return "skipped"
    if item.status.startswith("已暫停"):
        return "paused"
    if item.status.startswith(("處理中", "下載中", "探測音質", "封面／歌詞封裝")):
        return "active"
    if item.status.startswith("失敗") or item.status == "已取消" or bool(item.error):
        return "error"
    return "pending"


class _QueueMixin:
    """Download queue table rendering, persistence, actions, and worker coordination."""

    @staticmethod
    def _is_hires_queue_item(item: GDQueueItem) -> bool:
        return "24-bit" in item.quality_text or (
            item.track.quality is not None and item.track.quality.is_24bit_lossless
        )

    @staticmethod
    def _is_flac_queue_item(item: GDQueueItem) -> bool:
        return ("FLAC" in item.quality_text) or (
            item.track.quality is not None and item.track.quality.is_flac
        )

    def _has_pending_queue_items(self) -> bool:
        return any(_queue_item_state(it) in ("pending", "error", "active", "paused") for it in self._gd_queue)

    def _has_failed_queue_items(self) -> bool:
        return any(_queue_item_state(it) == "error" for it in self._gd_queue)

    def _has_done_queue_items(self) -> bool:
        return any(_queue_item_state(it) in ("done", "skipped") for it in self._gd_queue)

    def _guard_queue_idle(self) -> bool:
        if self._workers.is_queue_busy:
            self.toast.show_toast("下載中，請先停止再調整", level="info")
            return False
        return True

    def _sync_queue_start_button(self, *, busy: bool | None = None) -> None:
        if not hasattr(self, "queue_view_start_btn"):
            return
        q_active = self._is_active_queue_download(busy)
        pal = getattr(self, "_palette", None)
        primary_fg = accent_fg_hex(pal.accent) if pal is not None else "#FFFFFF"
        if q_active:
            self.queue_view_start_btn.setText("停止下載")
            self.queue_view_start_btn.setIcon(make_icon("stop", primary_fg, size=15))
            self.queue_view_start_btn.setToolTip("停止下載")
            self.queue_view_start_btn.setEnabled(True)
        else:
            self.queue_view_start_btn.setText("開始下載")
            self.queue_view_start_btn.setIcon(make_icon("download", primary_fg, size=15))
            self.queue_view_start_btn.setToolTip("開始下載")
            self.queue_view_start_btn.setEnabled(self._has_pending_queue_items())
        self._sync_queue_pause_button(busy=q_active)

    def _sync_queue_pause_button(self, *, busy: bool | None = None) -> None:
        if not hasattr(self, "queue_pause_btn"):
            return
        q_active = self._is_active_queue_download(busy)
        self.queue_pause_btn.setVisible(q_active)
        self.queue_pause_btn.setEnabled(q_active)
        if not q_active:
            return
        paused = self._workers.is_queue_paused()
        pal = getattr(self, "_palette", None)
        icon_col = (pal.accent if paused else pal.text) if pal is not None else "#FFFFFF"
        if paused:
            self.queue_pause_btn.setText("繼續下載")
            self.queue_pause_btn.setIcon(make_icon("play", icon_col, size=14))
            self.queue_pause_btn.setToolTip("繼續下載")
        else:
            self.queue_pause_btn.setText("暫停下載")
            self.queue_pause_btn.setIcon(make_icon("pause", icon_col, size=14))
            self.queue_pause_btn.setToolTip("暫停下載")

    def _on_queue_pause_or_resume_clicked(self) -> None:
        if not self._is_active_queue_download():
            return
        paused = self._workers.toggle_queue_pause()
        self._sync_queue_pause_button(busy=True)
        if hasattr(self, "_sync_progress_visibility"):
            self._sync_progress_visibility()
        for idx, item in enumerate(self._gd_queue):
            st = _queue_item_state(item)
            if paused and st == "active":
                item.status = "已暫停"
                item.speed_bps = 0.0
                self._update_queue_row(idx, item)
                qbar = getattr(self, "queue_stage_bar", None)
                if qbar is not None and qbar.isVisible():
                    qbar.set_stage(
                        "paused",
                        progress=item.progress,
                        downloaded_bytes=item.downloaded_bytes,
                        total_bytes=item.total_bytes,
                        track_name=item.track.name,
                    )
                break
            if not paused and st == "paused":
                item.status = "下載中..."
                self._update_queue_row(idx, item)
                break
        if paused:
            self._on_speed_changed(0.0)
            self.status_label.setText("佇列下載已暫停")
        else:
            self.status_label.setText("已繼續佇列下載")

    def _on_queue_start_or_stop_clicked(self) -> None:
        if self._is_active_queue_download():
            self._cancel_queue_task()
        else:
            self._trigger_gd_queue_download()

    def _persist_queue(self) -> None:
        try:
            save_task_queue(self._gd_queue, path=self._tasks_path)
        except Exception:
            pass

    def _refresh_gd_queue_bar(self) -> None:
        q_busy = self._is_active_queue_download()
        count = len(self._gd_queue)
        pending = sum(1 for it in self._gd_queue if _queue_item_state(it) not in ("done", "skipped"))
        self.queue_mode_btn.set_badge_count(count)
        self.queue_mode_btn.setToolTip(f"下載佇列（{count}）· Ctrl+4" if count > 0 else "下載佇列 · Ctrl+4")
        self.queue_status_label.setText(f"佇列：{count} 首" if pending == count else f"佇列：{pending} 待載 / {count} 筆")
        self.queue_add_btn.setEnabled(bool(self._candidates))
        self.queue_start_btn.setEnabled(not q_busy and pending > 0)
        # Avoid duplicating queue start/status inside right inspector footer while already on the Queue page
        in_queue_page = self._mode == "queue"
        self.queue_status_label.setVisible(not in_queue_page)
        self.queue_start_btn.setVisible(not in_queue_page)
        self._sync_queue_start_button(busy=q_busy)
        self.queue_retry_failed_btn.setEnabled(not q_busy and self._has_failed_queue_items())
        self.queue_clear_done_btn.setEnabled(not q_busy and self._has_done_queue_items())
        self.queue_clear_all_btn.setEnabled(not q_busy and count > 0)
        self.queue_view_summary_label.setText(
            f"共 {count} 首 · {pending} 待載" if count > 0 else "尚無佇列項目"
        )

    def _refresh_queue_table(self) -> None:
        self.queue_table.setRowCount(len(self._gd_queue))
        for row, item in enumerate(self._gd_queue):
            self._update_queue_row(row, item)
        self._queue_col_layout.refit()
        self.queue_table_wrap.set_empty(len(self._gd_queue) == 0)
        self._refresh_gd_queue_bar()
        if self._mode == "queue":
            self._refresh_filter_bars()
            self.apply_sidebar_filter(self._queue_filter)
        if hasattr(self, "_refresh_candidate_duplicate_badges"):
            self._refresh_candidate_duplicate_badges()

    def _update_queue_row(self, row: int, item: GDQueueItem) -> None:
        if not (0 <= row < self.queue_table.rowCount()):
            return
        t = item.track
        is_hires = self._is_hires_queue_item(item)
        prog_state = _queue_item_state(item)
        main_item = QTableWidgetItem(t.name)
        main_item.setData(ROLE_PRIMARY, t.name)
        main_item.setData(ROLE_SUBTITLE, f"{t.artist_str or '未知歌手'} · {t.source_label}")
        main_item.setData(ROLE_ICON_NAME, "disc" if is_hires else "music")
        main_item.setData(
            ROLE_ICON_COLOR,
            {"done": "success", "error": "error", "skipped": "warning", "paused": "warning"}.get(prog_state, "accent"),
        )
        self.queue_table.setItem(row, 0, main_item)

        qual_txt = item.quality_text or (format_bytes(item.total_bytes) if item.total_bytes > 0 else "—")
        qual_item = QTableWidgetItem(qual_txt)
        qual_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_table.setItem(row, 1, qual_item)

        prog_item = QTableWidgetItem(f"{item.progress}%")
        prog_item.setData(ROLE_PROGRESS, item.progress)
        prog_item.setData(ROLE_TASK_STATE, prog_state)
        self.queue_table.setItem(row, 2, prog_item)

        if prog_state == "active":
            if item.status.startswith("封面／歌詞封裝"):
                stat_primary = "封面／歌詞封裝"
                stat_sub = "正在寫入標籤、封面與歌詞"
            elif item.speed_bps > 0:
                stat_primary = f"{format_speed(item.speed_bps)} · 下載中"
                if item.downloaded_bytes > 0 and item.total_bytes > 0:
                    eta = format_eta(max(0, item.total_bytes - item.downloaded_bytes), item.speed_bps)
                    base_sz = f"{format_bytes(item.downloaded_bytes)} / {format_bytes(item.total_bytes)}"
                    stat_sub = f"{base_sz} · {eta}" if eta else base_sz
                else:
                    stat_sub = "串流下載中"
            else:
                stat_primary = "探測音質" if item.status.startswith("處理中") else item.status
                stat_sub = (
                    f"{format_bytes(item.downloaded_bytes)} / {format_bytes(item.total_bytes)}"
                    if (item.downloaded_bytes > 0 and item.total_bytes > 0)
                    else "正在驗證最高無損規格"
                )
            stat_color = "accent"
        elif prog_state == "paused":
            stat_primary = "已暫停"
            stat_sub = (
                f"{format_bytes(item.downloaded_bytes)} / {format_bytes(item.total_bytes)}"
                if (item.downloaded_bytes > 0 and item.total_bytes > 0)
                else "點擊繼續下載"
            )
            stat_color = "warning"
        elif prog_state == "done":
            stat_primary = "已完成"
            stat_sub = item.output_path.name if item.output_path is not None else ""
            stat_color = "success"
        elif prog_state == "error":
            stat_primary = "已取消" if item.status == "已取消" else "失敗"
            stat_sub = item.error or item.status.replace("失敗：", "")
            stat_color = "error"
        elif prog_state == "skipped":
            stat_primary = "已跳過"
            stat_sub = item.output_path.name if item.output_path is not None else "檔案已存在"
            stat_color = "warning"
        else:
            stat_primary = "等待中"
            stat_sub = ""
            stat_color = "muted"

        stat_item = QTableWidgetItem(stat_primary)
        stat_item.setData(ROLE_PRIMARY, stat_primary)
        stat_item.setData(ROLE_PRIMARY_COLOR, stat_color)
        stat_item.setData(ROLE_SUBTITLE, stat_sub)
        self.queue_table.setItem(row, 3, stat_item)
        time_item = QTableWidgetItem(item.created_at)
        time_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.queue_table.setItem(row, 4, time_item)

    def _add_tracks_to_gd_queue(self, tracks: list[GDTrack], *, candidate_pool: list[GDTrack] | None = None) -> int:
        """Append tracks to queue tail without blocking active queue downloads, deduplicating by (source, id)."""
        existing_keys = {(it.track.source, it.track.id) for it in self._gd_queue}
        added = 0
        cur_bundle_key = (
            (self._current_bundle.selected_track.source, self._current_bundle.selected_track.id)
            if (self._current_bundle is not None and self._current_bundle.local_audio_path is None)
            else None
        )
        for t in tracks:
            key = (t.source, t.id)
            if key in existing_keys:
                continue
            existing_keys.add(key)
            cands = list(candidate_pool) if candidate_pool is not None else [t]
            is_inspected = cur_bundle_key is not None and key == cur_bundle_key
            item_kwargs: dict[str, Any] = {
                "track": self._current_bundle.selected_track if is_inspected and self._current_bundle is not None else t,
                "candidates": cands,
                "selected_cover": self._current_cover if is_inspected else None,
            }
            if is_inspected and self._current_bundle is not None:
                sel_tr = self._current_bundle.selected_track
                if sel_tr.quality is not None:
                    item_kwargs["quality_text"] = sel_tr.quality.quality_label()
                    item_kwargs["total_bytes"] = int(sel_tr.quality.total_bytes or 0)
                item_kwargs["edited_title"] = self.title_edit.text().strip()
                item_kwargs["edited_artist"] = self.artist_edit.text().strip()
                item_kwargs["edited_album"] = self.album_edit.text().strip()
                item_kwargs["edited_track_number"] = self.track_num_edit.text().strip()
                item_kwargs["edited_year"] = self.year_edit.text().strip()
                item_kwargs["edited_album_artist"] = self.album_artist_edit.text().strip()
                lyr_text = self.lyrics_edit.toPlainText()
                if (
                    getattr(self, "_lyrics_cleared", False)
                    or self.settings.lyrics_style == LyricsStyle.NONE
                ):
                    item_kwargs["edited_lyrics"] = ""
                elif self._current_bundle.lyrics is not None or lyr_text.strip():
                    item_kwargs["edited_lyrics"] = lyr_text
            self._gd_queue.append(GDQueueItem(**item_kwargs))
            added += 1
        if added == 0:
            self.toast.show_toast("所選曲目已在下載佇列中", level="info")
            return 0
        self._persist_queue()
        self._refresh_queue_table()
        msg = f"已加入 {added} 首至下載佇列（共 {len(self._gd_queue)} 首）"
        self.status_label.setText(msg)
        self.toast.show_toast(msg, level="success")
        return added

    def _add_selected_to_gd_queue(self, explicit_rows: list[int] | None = None) -> None:
        rows = explicit_rows if explicit_rows is not None else self._selected_candidate_rows()
        if not rows:
            return
        selected = [self._candidates[r] for r in rows if 0 <= r < len(self._candidates)]
        self._add_tracks_to_gd_queue(selected, candidate_pool=self._candidates)

    def _confirm_clear_gd_queue(self) -> None:
        if not self._gd_queue or not self._guard_queue_idle():
            return
        ans = QMessageBox.question(
            self,
            "清空佇列",
            f"清空全部 {len(self._gd_queue)} 筆佇列項目？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._clear_gd_queue()

    def _cleanup_queue_item_part_files(self, items: list[GDQueueItem]) -> None:
        out_dir = Path(self.settings.output_dir)
        if not out_dir.is_dir():
            return
        for it in items:
            if not it.task_id:
                continue
            for p in out_dir.rglob(f".mtb_dl_{it.task_id}*"):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass

    def _clear_gd_queue(self) -> None:
        if not self._guard_queue_idle():
            return
        self._cleanup_queue_item_part_files(self._gd_queue)
        self._gd_queue.clear()
        self._persist_queue()
        self._refresh_queue_table()
        self.status_label.setText("已清空下載佇列")
        self.toast.show_toast("已清空下載佇列", level="info")

    def _clear_completed_gd_queue(self) -> None:
        if not self._guard_queue_idle():
            return
        before = len(self._gd_queue)
        self._gd_queue = [it for it in self._gd_queue if _queue_item_state(it) not in ("done", "skipped")]
        removed = before - len(self._gd_queue)
        self._persist_queue()
        self._refresh_queue_table()
        if removed:
            self.toast.show_toast(f"已清除 {removed} 筆完成項目", level="info")

    def _upsert_direct_export_queue_item(
        self,
        bundle: TrackBundle,
        *,
        cover: CoverArt | None = None,
        candidates: list[GDTrack] | None = None,
        title: str = "",
        artist: str = "",
        album: str = "",
        track_number: str = "",
        year: str = "",
        album_artist: str = "",
        lyrics: str | None = None,
    ) -> tuple[int, GDQueueItem]:
        """Insert or reuse a GDQueueItem so direct single-track exports appear live in the Download Queue."""
        track = bundle.selected_track
        key = (track.source, track.id)
        q_text = track.quality.quality_label() if track.quality is not None else ""
        tot_bytes = int(track.quality.total_bytes or 0) if track.quality is not None else 0
        cands = list(candidates) if candidates else list(bundle.probed_counterparts or [track])

        existing_idx = next(
            (i for i, it in enumerate(self._gd_queue) if (it.track.source, it.track.id) == key),
            -1,
        )
        if existing_idx >= 0:
            item = self._gd_queue[existing_idx]
            item.track = track
            item.candidates = cands
            item.selected_cover = cover or bundle.cover
            item.quality_text = q_text or item.quality_text
            if tot_bytes > 0:
                item.total_bytes = tot_bytes
            item.downloaded_bytes = 0
            item.speed_bps = 0.0
            item.progress = 5
            item.error = ""
            item.output_path = None
            item.status = "下載中..."
            item.created_at = datetime.now().strftime("%Y-%m-%d %H:%M")
            item.edited_title = title
            item.edited_artist = artist
            item.edited_album = album
            item.edited_track_number = track_number
            item.edited_year = year
            item.edited_album_artist = album_artist
            item.edited_lyrics = lyrics
            idx = existing_idx
        else:
            item = GDQueueItem(
                track=track,
                candidates=cands,
                status="下載中...",
                progress=5,
                total_bytes=tot_bytes,
                quality_text=q_text,
                selected_cover=cover or bundle.cover,
                edited_title=title,
                edited_artist=artist,
                edited_album=album,
                edited_track_number=track_number,
                edited_year=year,
                edited_album_artist=album_artist,
                edited_lyrics=lyrics,
            )
            self._gd_queue.append(item)
            idx = len(self._gd_queue) - 1
        self._persist_queue()
        self._refresh_queue_table()
        return idx, item

    def _handle_queue_cancelled(self) -> None:
        """Reset any in-flight queue item cleanly when user cancels mid-download."""
        changed = False
        for item in self._gd_queue:
            if _queue_item_state(item) in ("active", "paused"):
                item.status = "已取消"
                item.speed_bps = 0.0
                changed = True
        if changed:
            self._persist_queue()
            self._refresh_queue_table()
        tb = getattr(self, "_taskbar_progress", None)
        if tb is not None:
            tb.clear(self)
        qbar = getattr(self, "queue_stage_bar", None)
        if qbar is not None:
            qbar.reset()
            qbar.setVisible(False)

    def _start_queue_worker(self, status_text: str, *, only_indices: set[int] | None = None) -> None:
        kwargs: dict[str, Any] = {
            "preview_cache_lookup": lambda tr, br: self.preview_cache.get(
                PreviewAudioCache.make_key(tr.source, tr.id, br)
            ),
        }
        if only_indices is not None:
            kwargs["only_indices"] = only_indices
        if getattr(self.pipeline.run_gd_queue_export, "__func__", None) is MusicPipeline.run_gd_queue_export:
            kwargs["preserve_part_event"] = self._closing_preserve_parts
        self._launch_worker(
            self.pipeline.run_gd_queue_export,
            self._gd_queue,
            on_success=self._on_gd_queue_finished,
            status_text=status_text,
            use_worker_callbacks=True,
            use_pause_callback=True,
            use_item_callback=True,
            use_speed_callback=True,
            is_queue_job=True,
            job_kind="queue",
            **kwargs,
        )

    def _retry_failed_queue_items(self) -> None:
        if not self._guard_queue_idle():
            return
        indices = {idx for idx, it in enumerate(self._gd_queue) if _queue_item_state(it) == "error"}
        if not indices:
            return
        if hasattr(self.pipeline.gd_client, "clear_retry_cooldowns"):
            self.pipeline.gd_client.clear_retry_cooldowns()
        elif hasattr(self.pipeline.gd_client, "reset_service_health"):
            self.pipeline.gd_client.reset_service_health()
        for idx in indices:
            self._gd_queue[idx].status = "待下載"
            self._gd_queue[idx].error = ""
            self._gd_queue[idx].progress = 0
        self._refresh_queue_table()
        self._start_queue_worker(f"正在重試 {len(indices)} 筆失敗佇列任務...", only_indices=indices)

    def _trigger_gd_queue_download(self) -> None:
        if not self._has_pending_queue_items() or not self._guard_queue_idle():
            return
        if hasattr(self.pipeline.gd_client, "clear_retry_cooldowns"):
            self.pipeline.gd_client.clear_retry_cooldowns()
        elif hasattr(self.pipeline.gd_client, "reset_service_health"):
            self.pipeline.gd_client.reset_service_health()
        pending_count = sum(1 for it in self._gd_queue if _queue_item_state(it) not in ("done", "skipped"))
        self._start_queue_worker(f"佇列下載中 ({pending_count} 首)...")

    def _start_single_queue_item(self, row: int, *, is_retry: bool = False) -> bool:
        if not (0 <= row < len(self._gd_queue)) or not self._guard_queue_idle():
            return False
        if hasattr(self.pipeline.gd_client, "clear_retry_cooldowns"):
            self.pipeline.gd_client.clear_retry_cooldowns()
        elif hasattr(self.pipeline.gd_client, "reset_service_health"):
            self.pipeline.gd_client.reset_service_health()
        item = self._gd_queue[row]
        item.status = "待下載"
        item.error = ""
        item.progress = 0
        self._update_queue_row(row, item)
        verb = "正在重試" if is_retry else "正在下載"
        self._start_queue_worker(f"{verb}：{item.track.name}...", only_indices={row})
        return True

    def _on_queue_row_double_clicked(self, row: int, _col: int) -> None:
        if not (0 <= row < len(self._gd_queue)):
            return
        item = self._gd_queue[row]
        state = _queue_item_state(item)
        if item.output_path is not None and item.output_path.exists():
            self._reveal_in_explorer(item.output_path)
        elif state in ("pending", "error"):
            self._start_single_queue_item(row, is_retry=(state == "error"))

    def _remove_queue_row(self, row: int) -> None:
        if not (0 <= row < len(self._gd_queue)):
            return
        item = self._gd_queue[row]
        if self._workers.is_queue_busy and _queue_item_state(item) in ("active", "paused"):
            self.toast.show_toast("正在下載中的項目無法直接移除，請先取消", level="info")
            return
        del self._gd_queue[row]
        self._cleanup_queue_item_part_files([item])
        self._persist_queue()
        self._refresh_queue_table()

    def _move_queue_row(self, row: int, delta: int) -> None:
        if not self._guard_queue_idle():
            return
        target = row + delta
        if not (0 <= row < len(self._gd_queue) and 0 <= target < len(self._gd_queue)):
            return
        self._gd_queue[row], self._gd_queue[target] = self._gd_queue[target], self._gd_queue[row]
        self._persist_queue()
        self._refresh_queue_table()
        self.queue_table.selectRow(target)

    def _build_queue_context_menu(self, row: int) -> tuple[StyledMenu, dict[str, Any]]:
        item = self._gd_queue[row]
        state = _queue_item_state(item)
        queue_busy = self._workers.is_queue_busy
        menu = StyledMenu(self)

        act_download = menu.addAction("立即下載")
        act_download.setEnabled(not queue_busy and state in ("pending", "done", "skipped"))
        act_retry = menu.addAction("重試下載")
        act_retry.setEnabled(not queue_busy and state == "error")

        menu.addSeparator()
        act_reveal = menu.addAction("開啟檔案位置") if (item.output_path and item.output_path.exists()) else None
        act_copy = menu.addAction("複製歌手與歌名")

        menu.addSeparator()
        act_up = menu.addAction("上移一項") if row > 0 else None
        if act_up is not None:
            act_up.setEnabled(not queue_busy)
        act_down = menu.addAction("下移一項") if row < len(self._gd_queue) - 1 else None
        if act_down is not None:
            act_down.setEnabled(not queue_busy)
        act_remove = menu.addAction("移除項目")
        act_remove.setEnabled(not (queue_busy and state in ("active", "paused")))

        return menu, {
            "download": act_download,
            "retry": act_retry,
            "reveal": act_reveal,
            "copy": act_copy,
            "up": act_up,
            "down": act_down,
            "remove": act_remove,
        }

    def _on_queue_context_menu(self, pos: Any) -> None:
        row = self.queue_table.rowAt(pos.y())
        if not (0 <= row < len(self._gd_queue)):
            return
        item = self._gd_queue[row]
        menu, actions = self._build_queue_context_menu(row)

        chosen = menu.exec(self.queue_table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen == actions["download"]:
            self._start_single_queue_item(row, is_retry=False)
        elif chosen == actions["retry"]:
            self._start_single_queue_item(row, is_retry=True)
        elif actions["reveal"] is not None and chosen == actions["reveal"] and item.output_path is not None:
            self._reveal_in_explorer(item.output_path)
        elif chosen == actions["copy"]:
            cb = QApplication.clipboard()
            if cb is not None:
                cb.setText(f"{item.track.artist_str} - {item.track.name}".strip(" -"))
            self.toast.show_toast(f"已複製：{item.track.artist_str} - {item.track.name}")
        elif actions["up"] is not None and chosen == actions["up"]:
            self._move_queue_row(row, -1)
        elif actions["down"] is not None and chosen == actions["down"]:
            self._move_queue_row(row, 1)
        elif chosen == actions["remove"]:
            self._remove_queue_row(row)

    def _on_gd_queue_item_updated(self, idx: int, item: GDQueueItem) -> None:
        real_idx = idx
        if not (0 <= real_idx < len(self._gd_queue) and self._gd_queue[real_idx].task_id == item.task_id):
            real_idx = next((i for i, it in enumerate(self._gd_queue) if it.task_id == item.task_id), -1)
        if real_idx < 0:
            return
        idx = real_idx
        self._update_queue_row(idx, item)
        self._refresh_gd_queue_bar()
        total_q = max(1, len(self._gd_queue))
        is_direct_only = (
            item is getattr(self, "_direct_export_queue_item", None)
            and not self._is_active_queue_download()
        )
        if not is_direct_only:
            self.queue_status_label.setText(f"佇列：{idx + 1}/{total_q} 首")
            self.status_label.setText(f"佇列 ({idx + 1}/{total_q})：{item.track.name} — {item.status}")
        st_kind = _queue_item_state(item)
        tb = getattr(self, "_taskbar_progress", None)
        if tb is not None:
            completed_pct = int(round(((idx * 100) + max(0, min(100, item.progress))) / total_q))
            tb.set_state(self, "paused" if st_kind == "paused" else "normal")
            tb.set_progress(self, completed_pct, 100)
        qbar = getattr(self, "queue_stage_bar", None)
        if qbar is not None:
            if st_kind == "paused":
                qbar.setVisible(True)
                qbar.set_stage(
                    "paused",
                    progress=item.progress,
                    downloaded_bytes=item.downloaded_bytes,
                    total_bytes=item.total_bytes,
                    track_name=item.track.name,
                )
            elif st_kind == "active":
                qbar.setVisible(True)
                if item.status.startswith("封面／歌詞封裝"):
                    qbar.set_stage("packaging", progress=item.progress, track_name=item.track.name)
                elif item.status.startswith("下載中") or item.speed_bps > 0 or item.downloaded_bytes > 0:
                    qbar.set_stage(
                        "downloading",
                        progress=item.progress,
                        speed_bps=item.speed_bps,
                        downloaded_bytes=item.downloaded_bytes,
                        total_bytes=item.total_bytes,
                        track_name=item.track.name,
                    )
                else:
                    qbar.set_stage("probing", track_name=item.track.name)
            elif st_kind == "done":
                qbar.set_stage("done", progress=100, track_name=item.track.name)
        if st_kind in ("done", "error", "skipped"):
            self._persist_queue()
            if self._mode == "queue":
                self._refresh_filter_bars()

    def _on_gd_queue_finished(self, summary: tuple[int, int]) -> None:
        ok, failed = summary
        tb = getattr(self, "_taskbar_progress", None)
        if tb is not None:
            tb.clear(self)
        qbar = getattr(self, "queue_stage_bar", None)
        if qbar is not None:
            qbar.reset()
            qbar.setVisible(False)
        self._persist_queue()
        self._refresh_queue_table()
        if hasattr(self, "_schedule_output_dir_refresh"):
            self._schedule_output_dir_refresh(force=True)
        pending_rem = sum(1 for it in self._gd_queue if _queue_item_state(it) == "pending")
        gd_state = (
            self.pipeline.gd_client.get_service_health()[0]
            if hasattr(self.pipeline.gd_client, "get_service_health")
            else "ok"
        )
        if failed > 0 and pending_rem > 0 and gd_state == "offline":
            msg = f"GD API 暫時無法連線，已暫停剩餘 {pending_rem} 筆任務（可稍後點擊「重試失敗」或「開始下載」）"
            self.status_label.setText(msg)
            self.toast.show_toast(msg, level="warning", duration_ms=5500)
        else:
            msg = f"佇列下載完成：成功 {ok} 首，失敗 {failed} 首"
            self.status_label.setText(msg)
            self.toast.show_toast(msg, level="success" if failed == 0 else "warning")
        self._notify_tray("佇列下載完成", msg)
