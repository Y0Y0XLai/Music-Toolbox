"""Unit and offscreen GUI tests for HTTP Range resume, LDDC cache recovery, bilingual lyrics, duplicate badges, QSS split, multi-stage ETA, and tray deep sleep."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
import pytest
from LDDC.common.models import Lyrics, LyricsData, LyricsLine, LyricsType, LyricsWord, SongInfo, Source
from PySide6.QtWidgets import QApplication

from music_toolbox.config import load_settings, save_settings
from music_toolbox.duplicate_guard import OutputDirIndex
from music_toolbox.gd_client import GDClient, RateLimiter
from music_toolbox.lyrics_service import (
    _call_lddc_resilient,
    _is_corrupt_sqlite_error,
    format_lddc_lyrics_orig_only,
    recover_lddc_cache,
    shift_lddc_lyrics,
)
from music_toolbox.models import (
    AppSettings,
    CloseBehavior,
    CoverArt,
    DownloadCancelledError,
    GDQueueItem,
    GDTrack,
    LyricsStyle,
)
from music_toolbox.ui.lyrics_preview import DualModeLyricsView
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.queue_controller import _queue_item_state
from music_toolbox.ui.settings_dialog import SettingsDialog
from music_toolbox.ui.widgets import ROLE_BADGE_TEXT
from music_toolbox.ui.win_chrome import trim_process_working_set


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_download_audio_http_range_resume_and_fallback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _dur, _ce=None: None))
    payload = b"fLaC" + (b"0123456789ABCDEF" * 64)  # 1028 bytes
    split_at = 400
    seen_ranges: list[str | None] = []

    class _InterruptingStream(httpx.SyncByteStream):
        def __init__(self, chunk: bytes, fail_after: bool) -> None:
            self._chunk = chunk
            self._fail_after = fail_after

        def __iter__(self):
            yield self._chunk
            if self._fail_after:
                raise httpx.ReadError("simulated mid-stream disconnect")

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        rng = request.headers.get("Range")
        seen_ranges.append(rng)
        if calls["n"] == 1:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                stream=_InterruptingStream(payload[:split_at], fail_after=True),
                request=request,
            )
        assert rng == f"bytes={split_at}-"
        rem = payload[split_at:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(rem)),
                "Content-Range": f"bytes {split_at}-{len(payload) - 1}/{len(payload)}",
            },
            stream=_InterruptingStream(rem, fail_after=False),
            request=request,
        )

    cdn = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=cdn, cdn_client=cdn)
    try:
        dest = tmp_path / "resumed.flac"
        progress_events: list[tuple[int, int | None]] = []
        out = client.download_audio(
            "https://cdn.example/hi.flac",
            dest,
            progress_cb=lambda d, t: progress_events.append((d, t)),
        )
        assert out == dest
        assert dest.read_bytes() == payload
        assert seen_ranges == [None, f"bytes={split_at}-"]
        assert progress_events[-1] == (len(payload), len(payload))
        assert not dest.with_name(dest.name + ".part").exists()
    finally:
        client.close()

    # Fallback when server ignores Range and replies 200 OK
    calls2 = {"n": 0}

    def handler_no_range(request: httpx.Request) -> httpx.Response:
        calls2["n"] += 1
        if calls2["n"] == 1:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                stream=_InterruptingStream(payload[:200], fail_after=True),
                request=request,
            )
        return httpx.Response(
            200,
            headers={"Content-Length": str(len(payload))},
            content=payload,
            request=request,
        )

    cdn2 = httpx.Client(transport=httpx.MockTransport(handler_no_range))
    client2 = GDClient(min_interval_sec=0.0, api_client=cdn2, cdn_client=cdn2)
    try:
        dest2 = tmp_path / "fallback.flac"
        client2.download_audio("https://cdn.example/no_range.flac", dest2)
        assert dest2.read_bytes() == payload
    finally:
        client2.close()

    # Cancellation removes .part cleanly
    cancel = threading.Event()
    cancel.set()
    cdn3 = httpx.Client(transport=httpx.MockTransport(handler_no_range))
    client3 = GDClient(min_interval_sec=0.0, api_client=cdn3, cdn_client=cdn3)
    try:
        dest3 = tmp_path / "cancelled.flac"
        part3 = dest3.with_name(dest3.name + ".part")
        part3.write_bytes(b"partial")
        with pytest.raises(DownloadCancelledError):
            client3.download_audio("https://cdn.example/c.flac", dest3, cancel_event=cancel)
        assert not part3.exists()
    finally:
        client3.close()


def test_lddc_corrupt_sqlite_cache_recovery(tmp_path: Path, monkeypatch) -> None:
    assert _is_corrupt_sqlite_error(sqlite3.DatabaseError("database disk image is malformed")) is True
    assert _is_corrupt_sqlite_error(ValueError("unrelated")) is False

    corrupt_db = tmp_path / "cache.db"
    corrupt_wal = tmp_path / "cache.db-wal"
    corrupt_db.write_bytes(b"corrupted")
    corrupt_wal.write_bytes(b"wal")

    events: list[str] = []

    class _DummyCache:
        def close(self) -> None:
            events.append("close")

        def clear(self) -> int:
            events.append("clear")
            return 0

    assert recover_lddc_cache(cache_obj=_DummyCache(), cache_dir_override=tmp_path) is True
    assert not corrupt_db.exists()
    assert not corrupt_wal.exists()
    assert events == ["close", "clear"]

    # Resilient wrapper retries once after recovering corrupt cache
    attempts = {"n": 0}
    monkeypatch.setattr("music_toolbox.lyrics_service.recover_lddc_cache", lambda: True)

    def flaky_call() -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise sqlite3.DatabaseError("file is not a database")
        return "ok"

    assert _call_lddc_resilient(flaky_call) == "ok"
    assert attempts["n"] == 2


def test_bilingual_lyrics_opt_in_shift_and_settings_roundtrip(tmp_path: Path) -> None:
    info = SongInfo(source=Source.QM, title="群青", artist=["YOASOBI"], album="THE BOOK")
    lyr = Lyrics(info)
    lyr.types = {"orig": LyricsType.VERBATIM, "ts": LyricsType.LINEBYLINE}
    lyr["orig"] = LyricsData(
        [
            LyricsLine(1000, 3000, [LyricsWord(1000, 1800, "嗚呼"), LyricsWord(1800, 3000, "いつもの様に")]),
            LyricsLine(5000, 7500, [LyricsWord(5000, 7500, "過ぎる日々に")]),
        ]
    )
    lyr["ts"] = LyricsData(
        [
            LyricsLine(1000, 3000, [LyricsWord(1000, 3000, "啊 一如往常")]),
            LyricsLine(5000, 7500, [LyricsWord(5000, 7500, "流逝的日常")]),
        ]
    )

    orig_only = format_lddc_lyrics_orig_only(lyr, LyricsStyle.ENHANCED_LRC, include_translation=False)
    assert "嗚呼" in orig_only
    assert "一如往常" not in orig_only

    bilingual = format_lddc_lyrics_orig_only(lyr, LyricsStyle.ENHANCED_LRC, include_translation=True)
    assert "嗚呼" in bilingual
    assert "[00:01.000]啊 一如往常" in bilingual
    assert "[00:05.000]流逝的日常" in bilingual

    plain_bi = format_lddc_lyrics_orig_only(lyr, LyricsStyle.PLAIN_TEXT, include_translation=True)
    assert plain_bi.splitlines() == ["嗚呼いつもの様に", "啊 一如往常", "過ぎる日々に", "流逝的日常"]

    shifted = shift_lddc_lyrics(lyr, 500)
    shifted_bi = format_lddc_lyrics_orig_only(shifted, LyricsStyle.ENHANCED_LRC, include_translation=True)
    assert "[00:01.500]啊 一如往常" in shifted_bi
    assert "[00:05.500]流逝的日常" in shifted_bi

    cfg_path = tmp_path / "settings.json"
    assert AppSettings().include_translation_lyrics is False
    save_settings(AppSettings(output_dir=str(tmp_path), include_translation_lyrics=True), path=cfg_path)
    loaded = load_settings(path=cfg_path)
    assert loaded.include_translation_lyrics is True


def test_dual_mode_lyrics_bilingual_pair_highlight_and_keyboard_step() -> None:
    _get_app()
    lrc = (
        "[00:01.000]<00:01.000>嗚呼<00:01.500>いつもの様に\n"
        "[00:01.000]啊 一如往常\n"
        "[00:05.000]過ぎる日々に\n"
        "[00:05.000]流逝的日常\n"
    )
    view = DualModeLyricsView()
    seeks: list[float] = []
    view.seek_requested.connect(seeks.append)
    view.set_lyrics(lrc)

    assert view.preview_list.count() == 4
    row = view.set_playback_position(1.2)
    assert row == 0
    assert view._active_rows == {0, 1}

    # Stepping down skips the twin bilingual line (row 1) and lands directly on line pair 2 (row 2 -> 5.0s)
    next_row = view.step_preview_line(1)
    assert next_row == 2
    assert view._active_rows == {2, 3}
    assert seeks == [5.0]

    prev_row = view.step_preview_line(-1)
    assert prev_row == 0
    assert seeks == [5.0, 1.0]
    view.close()


def test_output_dir_index_badges_qss_split_stage_bar_and_tray_sleep(tmp_path: Path) -> None:
    app = _get_app()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    # Both pure {title}.flac and {artist} - {title}.flac stems are indexed as owned
    (out_dir / "群青.flac").write_bytes(b"fLaC")

    t_owned = GDTrack(id="1", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="p1", lyric_id="1", source="qobuz")
    t_live = GDTrack(id="2", name="群青 (Live)", artists=["YOASOBI"], album="THE BOOK", pic_id="p2", lyric_id="2", source="netease")
    t_queued = GDTrack(id="3", name="Starboy", artists=["The Weeknd"], album="Starboy", pic_id="p3", lyric_id="3", source="tidal")

    idx = OutputDirIndex()
    idx.refresh_sync(out_dir)
    hits = idx.lookup([t_owned, t_live, t_queued], output_dir=out_dir, queued_items=[GDQueueItem(track=t_queued, candidates=[t_queued])])
    assert hits == {"qobuz:1": "已擁有", "tidal:3": "已在佇列"}

    settings = AppSettings(
        output_dir=str(out_dir),
        theme_mode="dark",
        theme_preset="oled",
        accent_color="#2563EB",
        adaptive_accent=False,
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    win = MainWindow(settings, settings_path=tmp_path / "settings.json", tasks_path=tmp_path / "tasks.json")
    try:
        # 1. Duplicate badges on candidate table
        win._output_dir_index.refresh_sync(out_dir)
        win._gd_queue = [GDQueueItem(track=t_queued, candidates=[t_queued])]
        win.populate_candidates([t_owned, t_live, t_queued])
        assert win.candidate_table.item(0, 0).data(ROLE_BADGE_TEXT) == "已擁有"
        assert win.candidate_table.item(1, 0).data(ROLE_BADGE_TEXT) == ""
        assert win.candidate_table.item(2, 0).data(ROLE_BADGE_TEXT) == "已在佇列"

        # 2. True QSS split: changing accent updates MainWindow stylesheet without touching QApplication static stylesheet
        qapp_ss_before = app.styleSheet()
        static_key_before = win._last_static_theme_key
        win.settings.accent_color = "#EC4899"
        win._apply_theme()
        assert win._last_static_theme_key == static_key_before
        assert app.styleSheet() == qapp_ss_before
        assert "#EC4899" in win.styleSheet()

        # 3. Multi-stage queue progress bar & active state recognition
        q_item = win._gd_queue[0]
        q_item.status = "處理中..."
        assert _queue_item_state(q_item) == "active"
        win._on_gd_queue_item_updated(0, q_item)
        assert win.queue_stage_bar.current_stage == "probing"

        q_item.status = "下載中..."
        q_item.progress = 50
        q_item.speed_bps = 2_000_000.0
        q_item.downloaded_bytes = 10_000_000
        q_item.total_bytes = 20_000_000
        win._on_gd_queue_item_updated(0, q_item)
        assert win.queue_stage_bar.current_stage == "downloading"
        assert "約 5 秒" in win.queue_stage_bar.detail_label.text()

        q_item.status = "封面／歌詞封裝..."
        assert _queue_item_state(q_item) == "active"
        win._on_gd_queue_item_updated(0, q_item)
        assert win.queue_stage_bar.current_stage == "packaging"

        win._on_gd_queue_finished((1, 0))
        assert not win.queue_stage_bar.isVisible()

        # 4. Foreground direct-download status_label computes ETA from real remaining bytes (not 100 - pct!)
        eta_ready = threading.Event()
        eta_release = threading.Event()
        eta_done = threading.Event()

        def _fake_download_job(*, progress_cb=None, speed_cb=None, status_cb=None, cancel_event=None) -> str:
            if speed_cb:
                speed_cb(2_000_000.0)  # 2 MB/s
            if progress_cb:
                progress_cb(20_000_000, 60_000_000)  # 40 MB remaining -> 約 20 秒 (NOT 約 1 秒)
            eta_ready.set()
            eta_release.wait(timeout=3.0)
            return "ok"

        win._launch_worker(
            _fake_download_job,
            on_success=lambda _res: eta_done.set(),
            status_text="開始下載...",
            use_worker_callbacks=True,
            use_speed_callback=True,
            job_kind="gd_export",
        )
        assert eta_ready.wait(timeout=3.0)
        deadline = time.monotonic() + 2.0
        while "約 20 秒" not in win.status_label.text() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert win.status_label.text() == "下載中 33% · 約 20 秒"
        assert win.progress_pct_label.text() == "33%"
        eta_release.set()
        deadline = time.monotonic() + 2.0
        while not eta_done.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert eta_done.is_set()

        # 5. SettingsDialog exposes include_translation_cb cleanly
        dlg = SettingsDialog(win.settings, parent=win)
        dlg.include_translation_cb.setChecked(True)
        assert dlg.result_settings().include_translation_lyrics is True
        dlg.close()

        # 6. Preview 3s manual scroll hold + auto-resume AND edit-mode free scrolling without jumps
        from PySide6.QtCore import QPointF, Qt
        from PySide6.QtGui import QWheelEvent

        long_lrc = "\n".join(f"[{i // 60:02d}:{i % 60:02d}.00]Line number {i + 1} lyric text" for i in range(1, 51))
        win.lyrics_view.set_view_mode("preview")
        win.lyrics_view.set_lyrics(long_lrc)
        win.lyrics_view.resize(360, 140)
        app.processEvents()

        # Default cooldown is strictly 3000ms; shorten timer only for fast test verification
        assert win.lyrics_view._scroll_resume_timer.interval() == 3000
        win.lyrics_view._scroll_resume_timer.setInterval(80)

        win.lyrics_view.set_playback_position(2.0)
        app.processEvents()
        p_sb = win.lyrics_view.preview_list.verticalScrollBar()
        assert p_sb.maximum() > 0

        # Simulate user scrolling preview manually via wheel -> pauses auto-scroll for 3s
        wheel_ev = QWheelEvent(
            QPointF(20.0, 20.0),
            QPointF(20.0, 20.0),
            win.lyrics_view.preview_list.rect().topLeft(),
            win.lyrics_view.preview_list.rect().topLeft(),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QApplication.sendEvent(win.lyrics_view.preview_list.viewport(), wheel_ev)
        p_sb.setValue(p_sb.maximum())
        app.processEvents()
        held_scroll = p_sb.value()
        assert win.lyrics_view.is_auto_scroll_paused is True

        # Playback advances to line 10 while user scroll hold is active -> highlight moves, scrollbar stays put
        win.lyrics_view.set_playback_position(10.0)
        app.processEvents()
        assert win.lyrics_view._active_row == 9
        assert p_sb.value() == held_scroll

        # After cooldown expires with no user scrolling -> auto-scroll resumes to active row
        deadline = time.monotonic() + 1.0
        while win.lyrics_view.is_auto_scroll_paused and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.015)
        app.processEvents()
        assert win.lyrics_view.is_auto_scroll_paused is False
        assert p_sb.value() != held_scroll

        # Switch Preview -> Edit and manually scroll raw_editor during playback -> zero jumps!
        win.lyrics_view.set_view_mode("edit")
        app.processEvents()
        e_sb = win.lyrics_edit.verticalScrollBar()
        assert e_sb.maximum() > 0
        target_edit_scroll = max(1, e_sb.maximum() // 2)
        e_sb.setValue(target_edit_scroll)
        app.processEvents()
        assert e_sb.value() == target_edit_scroll

        win._highlight_lyric_line(1)
        win._highlight_lyric_line(45)
        win._highlight_lyric_line(5)
        app.processEvents()
        assert e_sb.value() == target_edit_scroll
        # Switching back to preview and returning to edit preserves editor scroll without jumping
        win.lyrics_view.set_view_mode("preview")
        app.processEvents()
        win.lyrics_view.set_view_mode("edit")
        app.processEvents()
        assert e_sb.value() == target_edit_scroll

        # 5. Tray deep sleep skips when visible, trims cover cache when hidden
        win.show()
        assert win._enter_tray_deep_sleep()["skipped"] is True

        win.pipeline.gd_client._cache_set(("cover", "qobuz", "old_pic"), CoverArt(b"x", "image/jpeg", 10, 10))
        win.hide()
        res = win._enter_tray_deep_sleep()
        assert res["skipped"] is False
        assert res["dropped_covers"] >= 1
        assert trim_process_working_set() is False  # Safe no-op in offscreen
    finally:
        win._quit_completely()
