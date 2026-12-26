"""Regression tests for connection pooling, two-stage lyric fetch, worker lifecycle, and UI optimizations."""

from __future__ import annotations

import os
import threading
import time
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from LDDC.common.models import Artist, LyricInfo, Lyrics, LyricsData, LyricsLine, LyricsType, LyricsWord, SongInfo, Source
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QWheelEvent
from PySide6.QtWidgets import QApplication, QHeaderView

from music_toolbox import lyrics_service
from music_toolbox.config import clear_app_caches
from music_toolbox.gd_client import GDClient
from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.lyrics_service import (
    fetch_best_lyrics,
    find_active_lyric_line_from_index,
    parse_lyric_timestamps,
)
from music_toolbox.models import (
    AppSettings,
    AudioQualityInfo,
    BatchItem,
    CoverArt,
    DownloadCancelledError,
    GDQueueItem,
    GDTrack,
    TrackBundle,
)
from music_toolbox.pipeline import MusicPipeline
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.settings_dialog import SettingsDialog
from music_toolbox.ui.theme import _prune_icon_cache_dir, build_app_qss
from music_toolbox.ui.widgets import ROLE_ICON_COLOR
from music_toolbox.updater import install_update_and_restart


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_cover(rgb: tuple[int, int, int] = (40, 120, 210)) -> CoverArt:
    data = make_solid_image_bytes(64, 64, rgb, fmt="JPEG")
    return CoverArt(data=data, mime="image/jpeg", width=64, height=64)


def test_gd_client_keepalive_lru_cache_and_cancel() -> None:
    client = GDClient(min_interval_sec=0.0, max_cache_entries=16, max_cover_entries=4)
    try:
        # Both HTTP clients keep connections warm for 60s instead of httpx's 5s default
        for http_c in (client.api_client, client.cdn_client):
            pool = http_c._transport._pool
            assert pool._keepalive_expiry == 60.0

        # JSON cache enforces LRU bound
        for i in range(25):
            client._cache_set(("json", i), {"idx": i})
        assert len(client._cache) <= 16
        assert client._cache_get(("json", 0)) is None
        assert client._cache_get(("json", 24)) == {"idx": 24}

        # Cover cache enforces independent tighter LRU bound
        for i in range(8):
            client._cache_set(("cover", "netease", str(i)), _make_cover((i * 20, 40, 80)))
        assert len(client._cover_cache) <= 4
        assert client._cache_get(("cover", "netease", "0")) is None
        assert client._cache_get(("cover", "netease", "7")) is not None

        # Pre-set cancel_event aborts probe_track_audio immediately before hitting network
        ev = threading.Event()
        ev.set()
        track = GDTrack(id="1", name="Song", artists=["Art"], album="Alb", pic_id="p", lyric_id="1", source="netease")
        with pytest.raises(DownloadCancelledError):
            client.probe_track_audio(track, cancel_event=ev)
    finally:
        client.close()


def test_lyrics_two_stage_skips_lrclib_and_second_candidate_on_clean_verbatim(monkeypatch) -> None:
    s1 = SongInfo(source=Source.QM, title="群青", artist=Artist(["YOASOBI"]), album="群青", duration=248000, id="1")
    s2 = SongInfo(source=Source.QM, title="群青", artist=Artist(["YOASOBI"]), album="群青", duration=248000, id="2")
    lyr1 = Lyrics(LyricInfo(source=Source.QM, songinfo=s1))
    lyr1["orig"] = LyricsData([LyricsLine(1000, 3000, [LyricsWord(1000, 2000, "嗚呼"), LyricsWord(2000, 3000, "青")])])
    lyr1.types["orig"] = LyricsType.VERBATIM

    searched_sources: list[Source] = []
    fetched_ids: list[str] = []

    def fake_search(source: Source, keyword: str, search_type, page: int = 1):
        searched_sources.append(source)
        return [s1, s2] if source == Source.QM else []

    def fake_get_lyrics(info: SongInfo):
        fetched_ids.append(str(info.id))
        return lyr1

    monkeypatch.setattr(lyrics_service, "search", fake_search)
    monkeypatch.setattr(lyrics_service, "get_lyrics", fake_get_lyrics)

    best, all_cands = fetch_best_lyrics("群青", ["YOASOBI"], album="群青", duration_sec=248.0)
    assert best is not None
    assert best.is_verbatim is True
    assert Source.LRCLIB in searched_sources  # Parallel query enables LRCLIB cross-alignment
    assert fetched_ids == ["1"]  # Stopped early after clean verbatim candidate #1
    assert len(all_cands) == 1


def test_lyrics_fetch_respects_cancel_event_without_blocking(monkeypatch) -> None:
    ev = threading.Event()

    def slow_search(source: Source, keyword: str, search_type, page: int = 1):
        time.sleep(2.5)
        return []

    monkeypatch.setattr(lyrics_service, "search", slow_search)
    timer = threading.Timer(0.15, ev.set)
    timer.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(DownloadCancelledError):
            fetch_best_lyrics("Slow Song", ["Artist"], cancel_event=ev)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.2
    finally:
        timer.cancel()


def test_parse_lyric_timestamps_bisect_matches_linear_lookup() -> None:
    sample = (
        "[ti:Demo]\n"
        "[00:01.000]Line 1\n"
        "[00:01.000]Line 1 duplicate ts\n"
        "[00:05.500]Line 3\n"
        "[999:00.00]***credit***\n"
    )
    idx = parse_lyric_timestamps(sample)
    assert find_active_lyric_line_from_index(idx, 0.5) is None
    assert find_active_lyric_line_from_index(idx, 1.0) == 2
    assert find_active_lyric_line_from_index(idx, 5.5) == 3


def test_export_bundle_throttles_progress_callbacks(tmp_path: Path, monkeypatch) -> None:
    out_dir = tmp_path / "out"
    pipe = MusicPipeline(settings=AppSettings(output_dir=str(out_dir), gd_min_interval_sec=0.0))
    try:
        t = GDTrack(
            id="1",
            name="ThrottleTest",
            artists=["Artist"],
            album="Alb",
            pic_id="",
            lyric_id="",
            source="netease",
            audio_url="https://cdn.example/a.flac",
            quality=AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=48000, extension=".flac"),
        )
        bundle = TrackBundle(selected_track=t)

        def fake_download(url, dest_path, progress_cb=None, cancel_event=None):
            total = 200 * 65536
            if progress_cb:
                progress_cb(0, total)
                for step in range(1, 201):
                    progress_cb(step * 65536, total)
            dest_path.write_bytes(b"fLaC")
            return dest_path

        def fake_embed(src, dest, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(src.read_bytes())
            return dest

        monkeypatch.setattr(pipe.gd_client, "download_audio", fake_download)
        monkeypatch.setattr("music_toolbox.pipeline.embed_all_metadata", fake_embed)

        prog_events: list[tuple[int, int | None]] = []
        pipe.export_bundle(
            bundle,
            title="ThrottleTest",
            artist="Artist",
            album="Alb",
            lyrics="",
            cover=None,
            progress_cb=lambda d, tot: prog_events.append((d, tot)),
        )
        # 200 synchronous chunks in <1ms should coalesce to boundary events (start + end) instead of 201 signals
        assert len(prog_events) <= 5
        assert prog_events[0][0] == 0
        assert prog_events[-1][0] == 200 * 65536
    finally:
        pipe.close()


def test_worker_retirement_queue_guard_soft_wrap_highlight_and_batch_non_clobber(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    win = MainWindow(
        settings=AppSettings(output_dir=str(tmp_path / "out"), adaptive_accent=False),
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    win.show()
    app.processEvents()
    try:
        # 1. Soft-wrap lyric highlight uses logical block number (findBlockByNumber), not visual wrapped line
        long_line = "[00:01.000]" + ("LongWrappedLyricSegment " * 12)
        second_line = "[00:05.000]Second Logical Line"
        win.lyrics_edit.setFixedWidth(220)
        win.lyrics_edit.setPlainText(f"{long_line}\n{second_line}\n")
        app.processEvents()
        monkeypatch.setattr(win.audio_player, "_state", "playing")
        win._on_preview_position_changed(5.2, 120.0)
        sels = win.lyrics_edit.extraSelections()
        assert len(sels) == 1
        assert sels[0].cursor.block().text() == second_line
        win._on_preview_state_changed("stopped")

        # 2. Batch export status updates must NOT overwrite active item's edited fields in right pane
        dummy_flac = tmp_path / "Track.flac"
        dummy_flac.write_bytes(b"fLaC")
        tr = GDTrack(id="1", name="Original Title", artists=["Art"], album="Alb", pic_id="", lyric_id="", source="joox")
        bundle = TrackBundle(
            selected_track=tr,
            local_audio_path=dummy_flac,
            local_quality=AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=48000),
        )
        item = BatchItem(
            audio_path=dummy_flac,
            checked=True,
            status="已備妥",
            bundle=bundle,
            edited_title="User Custom Title",
            edited_artist="Art",
            edited_album="Alb",
            edited_lyrics="[00:01.000]Custom Lyric",
        )
        win._mode = "batch"
        win._batch_items = [item]
        win._populate_batch_table()
        win._active_batch_idx = 0
        win._apply_batch_item_to_right_pane(item)
        assert win.title_edit.text() == "User Custom Title"

        # Simulate background export updating item status on same bundle
        item.status = "內嵌中..."
        win._on_batch_item_updated(0, item)
        assert win.title_edit.text() == "User Custom Title"
        assert "Custom Lyric" in win.lyrics_edit.toPlainText()

        # 3. Queue mutations are blocked while a queue worker is active
        q1 = GDQueueItem(track=tr, status="處理中...")
        q2 = GDQueueItem(track=GDTrack(id="2", name="Second", artists=["B"], album="", pic_id="", lyric_id="", source="netease"))
        win._gd_queue = [q1, q2]
        win._refresh_queue_table()

        class _RunningStub:
            def isRunning(self) -> bool:
                return True

            def cancel(self) -> None:
                pass

            def wait(self, _ms: int = 0) -> bool:
                return True

        win._workers.queue_worker = _RunningStub()
        win._workers._queue_job_seq = 1
        win._remove_queue_row(0)
        win._move_queue_row(0, 1)
        win._clear_gd_queue()
        assert len(win._gd_queue) == 2
        assert win._gd_queue[0] is q1
        win._workers.queue_worker = None
        win._workers._queue_job_seq = None

        # 4. Delegate respects 14px comfortable UI font size
        win.apply_theme_settings(ui_font_size=14)
        assert win._two_line_delegate._font_px == 14
        assert win.lyrics_edit.font().pixelSize() == 14

        # 5. Non-blocking worker launch retires previous slow worker cleanly without freezing UI
        blocker = threading.Event()

        def slow_job(cancel_event: threading.Event | None = None):
            while not blocker.is_set() and (cancel_event is None or not cancel_event.is_set()):
                time.sleep(0.02)
            return "first"

        results: list[str] = []
        win._launch_worker(slow_job, on_success=results.append, status_text="first", use_cancel_callback=True)
        first_worker = win._active_worker
        t0 = time.monotonic()
        win._launch_worker(lambda: "second", on_success=results.append, status_text="second")
        switch_elapsed = time.monotonic() - t0
        assert switch_elapsed < 0.25  # No 500ms blocking wait()
        blocker.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (
            bool(win._workers.retired_workers) or "second" not in results
        ):
            app.processEvents()
            time.sleep(0.02)
        assert results == ["second"]
        assert win._workers.retired_workers == []
    finally:
        win._quit_completely()
        app.processEvents()


def test_temp_icon_pruning_and_update_package_cleanup(tmp_path: Path) -> None:
    icon_dir = tmp_path / "icons"
    icon_dir.mkdir()
    for i in range(10):
        p = icon_dir / f"icon_{i:02d}.png"
        p.write_bytes(b"PNG")
        os.utime(p, (1000 + i, 1000 + i))
    _prune_icon_cache_dir(icon_dir, max_files=4)
    remaining = sorted(p.name for p in icon_dir.glob("*.png"))
    assert remaining == ["icon_06.png", "icon_07.png", "icon_08.png", "icon_09.png"]

    upd_dir = tmp_path / "music_toolbox_updates"
    upd_dir.mkdir()
    zip_path = upd_dir / "pkg.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("MusicToolbox/MusicToolbox.exe", b"EXE")
    app_root = tmp_path / "app"
    app_root.mkdir()
    script = install_update_and_restart(
        zip_path,
        app_root=app_root,
        is_frozen=True,
        launch_helper=False,
        cleanup_package=True,
        staging_base=tmp_path,
    )
    assert script.is_file()
    assert not zip_path.exists()
    assert not upd_dir.exists()


def test_audio_source_switcher_table_highlight_sync_and_cache_cleanup(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    assert "QTableWidget::item:selected:!active" in build_app_qss(is_dark=True, preset="oled")
    assert "QTableWidget::item:selected:!active" in build_app_qss(is_dark=False, preset="default")

    win = MainWindow(
        settings=AppSettings(output_dir=str(tmp_path / "out"), adaptive_accent=False),
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    win.show()
    app.processEvents()
    try:
        q16 = AudioQualityInfo(is_flac=True, bits_per_sample=16, sample_rate_hz=44100, total_bytes=28_000_000, duration_sec=230.0)
        q24 = AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=44100, total_bytes=45_000_000, duration_sec=230.0)
        t_ne = GDTrack(
            id="ne_1",
            name="Starboy (Explicit)",
            artists=["The Weeknd", "Daft Punk"],
            album="Starboy",
            pic_id="p1",
            lyric_id="l1",
            source="netease",
            audio_url="https://cdn.invalid/ne.flac",
            quality=q16,
        )
        t_jx = GDTrack(
            id="jx_1",
            name="Starboy (Explicit)",
            artists=["The Weeknd", "Daft Punk"],
            album="Starboy",
            pic_id="p2",
            lyric_id="l2",
            source="joox",
            audio_url="https://cdn.invalid/jx.flac",
            quality=q24,
        )
        called_load: list[str] = []
        monkeypatch.setattr(win, "_load_candidate_bundle", lambda tr: called_load.append(tr.id))
        win.populate_candidates([t_ne, t_jx])
        win.candidate_table.selectRow(0)
        called_load.clear()

        # Auto-upgraded bundle from NetEase -> JOOX enables integrated quality badge dropdown, note, and syncs left highlight
        bundle = TrackBundle(
            selected_track=t_jx,
            probed_counterparts=[t_ne, t_jx],
            selection_note="已自動改選 JOOX 同曲更高音質（24-bit FLAC · 44.1 kHz · 42.9 MiB）",
        )
        win.apply_bundle_to_ui(bundle)
        app.processEvents()

        from music_toolbox.ui.widgets import SafeComboBox

        assert isinstance(win.quality_badge, SafeComboBox)
        assert win.quality_badge.has_dropdown is True
        assert win.quality_badge.property("hasDropdown") == "true"
        assert win.quality_badge.property("qualityState") == "hi_res"
        assert win.quality_badge.option_count() == 2
        assert "24-bit 無損" in win.quality_badge.text()
        assert "(JOOX)" in win.quality_badge.text()
        option_texts = [win.quality_badge.option_text(i) for i in range(win.quality_badge.option_count())]
        assert len(option_texts) == 2
        assert any("(JOOX)" in txt and "24-bit 無損" in txt for txt in option_texts)
        assert any("(網易雲)" in txt and "16-bit FLAC" in txt for txt in option_texts)
        assert win.toast._banner.isVisible() is True
        assert "已擇優為 JOOX" in win.toast._label.text()
        assert win.candidate_table.currentRow() == 1

        # Clicking the counterpart row in the table switches instantaneously without re-calling pipeline
        win.candidate_table.selectRow(0)
        app.processEvents()
        assert called_load == []
        assert win._current_bundle.selected_track is t_ne
        assert win.quality_badge.property("qualityState") == "standard"
        assert "16-bit FLAC" in win.quality_badge.text()
        assert "(網易雲)" in win.quality_badge.text()
        assert win._preview_source == "https://cdn.invalid/ne.flac"
        assert not hasattr(win, "selection_note_label")

        # Switching back via integrated quality badge dropdown restores green hi_res state and table row 1
        jx_idx = next(
            i for i in range(win.quality_badge.option_count())
            if "(JOOX)" in win.quality_badge.option_text(i)
        )
        win.quality_badge.select_option(jx_idx, emit=True)
        app.processEvents()
        assert win._current_bundle.selected_track is t_jx
        assert win.quality_badge.property("qualityState") == "hi_res"
        assert "(JOOX)" in win.quality_badge.text()
        assert win.candidate_table.currentRow() == 1
        assert win._preview_source == "https://cdn.invalid/jx.flac"

        # Single-source bundle disables the integrated dropdown cleanly while preserving source label
        win.apply_bundle_to_ui(TrackBundle(selected_track=t_jx, probed_counterparts=[t_jx]))
        assert win.quality_badge.has_dropdown is False
        assert win.quality_badge.property("hasDropdown") == "false"
        assert "(JOOX)" in win.quality_badge.text()

        # LyricOffsetSpinBox parses manual +0 / 0.5 / -0.3 / +0.5s inputs and steps by 0.1s cleanly
        assert win.lyric_offset_spin.textFromValue(0.0) == "+0"
        assert win.lyric_offset_spin.textFromValue(0.1) == "+0.1"
        assert win.lyric_offset_spin.textFromValue(-0.3) == "-0.3"
        assert win.lyric_offset_spin.valueFromText("+0s") == 0.0
        assert win.lyric_offset_spin.valueFromText("0.5") == 0.5
        assert win.lyric_offset_spin.valueFromText("-1.2s") == -1.2

        # SearchHistoryPopup: shows on search bar focus/click, caps visible height at 6 rows (scrollable), removes & selects items
        for idx in range(9):
            win._record_search_history(f"Query {idx + 1}")
        assert len(win.settings.search_history) == 9
        assert win.settings.search_history[0] == "Query 9"

        win._refresh_search_history_popup(win.gd_search_box, filter_text=False)
        app.processEvents()
        popup = win.search_history_popup
        assert popup.isVisible() is True
        assert popup.list_widget.count() == 9
        # Viewport caps at MAX_VISIBLE_ROWS (6) so 7+ items scroll cleanly instead of growing unbounded
        assert popup.list_widget.height() == popup.MAX_VISIBLE_ROWS * popup.ROW_HEIGHT + 8

        # Removing one item updates persistence and keeps popup open with 8 items
        popup.query_removed.emit("Query 9")
        app.processEvents()
        assert "Query 9" not in win.settings.search_history
        assert popup.isVisible() is True
        assert popup.list_widget.count() == 8

        # Selecting an item fills search box and hides popup WITHOUT auto-triggering search
        triggered: list[str] = []
        monkeypatch.setattr(win, "trigger_search", lambda: triggered.append(win.search_input.text()))
        popup.query_selected.emit("Query 5")
        app.processEvents()
        assert win.search_input.text() == "Query 5"
        assert triggered == []
        assert popup.isVisible() is False

        # Candidate / queue table icons use live semantic tokens ("accent") so switching accent recolors immediately
        assert win.candidate_table.item(0, 0).data(ROLE_ICON_COLOR) == "accent"
        assert win.candidate_table.item(1, 0).data(ROLE_ICON_COLOR) == "accent"
        win.apply_theme_settings(theme_mode="dark", theme_preset="oled", accent_color="#F0ABFC")
        app.processEvents()
        assert win._two_line_delegate._resolve_token_color("accent", fallback=QColor("#000000")).name().upper() == "#F0ABFC"
        win.apply_theme_settings(theme_mode="dark", theme_preset="oled", accent_color="#34C759")
        app.processEvents()
        assert win._two_line_delegate._resolve_token_color("accent", fallback=QColor("#000000")).name().upper() == "#34C759"

        # Clear all empties history and hides popup
        win._refresh_search_history_popup(win.gd_search_box, filter_text=False)
        app.processEvents()
        assert popup.isVisible() is True
        popup.clear_all_btn.click()
        app.processEvents()
        assert win.settings.search_history == []
        assert popup.isVisible() is False

        # Dark theme popups (combo, menu, search history) use accent border for crisp visual separation
        oled_pink_qss = build_app_qss(is_dark=True, preset="oled", accent_hex="#F0ABFC")
        assert oled_pink_qss.count("border: 1px solid #F0ABFC;") >= 4

        # Wheel events on combos, unfocused spinboxes, and preview progress slider do not accidentally mutate state
        def _send_wheel(widget) -> None:
            ev = QWheelEvent(
                QPointF(4, 4),
                QPointF(4, 4),
                QPoint(0, 0),
                QPoint(0, -120),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.NoScrollPhase,
                False,
            )
            QApplication.sendEvent(widget, ev)

        style_before = win.lyric_style_combo.currentIndex()
        src_before = win.source_combo.currentIndex()
        _send_wheel(win.lyric_style_combo)
        _send_wheel(win.source_combo)
        assert win.lyric_style_combo.currentIndex() == style_before
        assert win.source_combo.currentIndex() == src_before

        win.lyric_offset_spin.clearFocus()
        win.lyric_offset_spin.setEnabled(True)
        off_before = win.lyric_offset_spin.value()
        _send_wheel(win.lyric_offset_spin)
        assert win.lyric_offset_spin.value() == off_before

        win.preview_slider.setEnabled(True)
        win.preview_slider.setValue(400)
        _send_wheel(win.preview_slider)
        assert win.preview_slider.value() == 400

        # QualityBadgeButton shares SafeComboBox's wheel guard & translucent ComboPopupContainer
        qb_before = win.quality_badge.current_index()
        _send_wheel(win.quality_badge)
        assert win.quality_badge.current_index() == qb_before
        win.quality_badge._configure_popup_frame()
        qb_container = win.quality_badge.view().parentWidget()
        assert qb_container is not None
        assert qb_container.objectName() == "ComboPopupContainer"
        assert qb_container.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True

        # StyledMenu uses translucent frameless flags so rounded borders never clip corners
        theme_menu, *_ = win._build_preset_preview_menu()
        assert theme_menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True

        # SettingsDialog About category exposes cache cleanup button, searchability & wheel-safe controls
        dlg = SettingsDialog(win.settings, parent=win)
        dlg_theme_before = dlg.theme_combo.currentIndex()
        _send_wheel(dlg.theme_combo)
        assert dlg.theme_combo.currentIndex() == dlg_theme_before
        dlg.interval_spin.clearFocus()
        dlg_iv_before = dlg.interval_spin.value()
        _send_wheel(dlg.interval_spin)
        assert dlg.interval_spin.value() == dlg_iv_before
        dlg.search_settings_edit.setText("清理快取")
        app.processEvents()
        assert dlg.page_stack.currentIndex() == 5
        assert dlg.clear_cache_btn.text() == "清理快取"
        dlg.close()
    finally:
        win._quit_completely()
        app.processEvents()

    # clear_app_caches removes only targeted temp subdirs without touching unrelated files
    icons_dir = tmp_path / "music_toolbox_ui_icons"
    upd_dir = tmp_path / "music_toolbox_updates"
    keep_file = tmp_path / "keep.txt"
    icons_dir.mkdir()
    upd_dir.mkdir()
    (icons_dir / "a.png").write_bytes(b"12345")
    (upd_dir / "old.zip").write_bytes(b"0" * 100)
    keep_file.write_text("safe", encoding="utf-8")

    removed, freed = clear_app_caches(temp_root=tmp_path, include_lddc=False)
    assert removed == 2
    assert freed == 105
    assert not icons_dir.exists()
    assert not upd_dir.exists()
    assert keep_file.read_text(encoding="utf-8") == "safe"


def test_toolbar_alignment_fixed_search_table_nowrap_skeleton_and_mode_isolation(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    win = MainWindow(
        settings=AppSettings(
            output_dir=str(tmp_path / "out"),
            theme_mode="dark",
            theme_preset="oled",
            adaptive_accent=False,
            ui_font_size=14,
            sidebar_visible=True,
        ),
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    win.resize(1080, 720)
    win.show()
    app.processEvents()
    try:
        # 1. Full-height sidebar with top-left App Icon + zero vertical/horizontal icon jump + icon-only collapsed rail
        assert win.windowTitle() == "Music Toolbox"
        assert not hasattr(win, "app_menu_btn")
        assert win.nav_sidebar.mapTo(win, QPoint(0, 0)) == QPoint(0, 0)
        assert win.top_toolbar.mapTo(win, QPoint(0, 0)) == QPoint(win.nav_sidebar.width(), 0)
        assert win.brand_logo_btn.isVisible() is True
        assert win.brand_title_label.isVisible() is True
        assert win.brand_title_label.text() == "Music Toolbox"
        assert win.sidebar_toggle_btn.isVisible() is True
        logo_center_exp = win.brand_logo_btn.mapTo(win, QPoint(0, 0)) + QPoint(
            win.brand_logo_btn.width() // 2, win.brand_logo_btn.height() // 2
        )
        nav_centers_exp = [
            btn.icon_label.mapTo(win, QPoint(0, 0)) + QPoint(btn.icon_label.width() // 2, btn.icon_label.height() // 2)
            for btn in win._nav_buttons
        ]
        for pt in nav_centers_exp:
            assert abs(pt.x() - logo_center_exp.x()) <= 1
        assert win.gd_mode_btn.title_label.isVisible() is True

        win.toggle_sidebar(animate=False)
        app.processEvents()
        assert win.top_toolbar.mapTo(win, QPoint(0, 0)) == QPoint(win.nav_sidebar.width(), 0)
        assert win.brand_logo_btn.isVisible() is True
        assert win.brand_title_label.isVisible() is False
        assert win.sidebar_toggle_btn.isVisible() is False
        logo_center_col = win.brand_logo_btn.mapTo(win, QPoint(0, 0)) + QPoint(
            win.brand_logo_btn.width() // 2, win.brand_logo_btn.height() // 2
        )
        assert logo_center_col == logo_center_exp
        for btn, exp_pt in zip(win._nav_buttons, nav_centers_exp, strict=True):
            col_pt = btn.icon_label.mapTo(win, QPoint(0, 0)) + QPoint(
                btn.icon_label.width() // 2, btn.icon_label.height() // 2
            )
            assert col_pt == exp_pt, f"Nav icon moved on collapse: {exp_pt} -> {col_pt}"
            assert btn.title_label.isVisible() is False
            assert bool(btn.toolTip())

        # Clicking the collapsed top-left App Logo expands the sidebar back cleanly
        win.brand_logo_btn.click()
        app.processEvents()
        assert win.nav_sidebar.width() == 240
        assert win.brand_title_label.isVisible() is True
        assert win.sidebar_toggle_btn.isVisible() is True

        # 2. Search box stays at the exact same (x, y, w, h) across all 4 modes
        rects = []
        for mode_name, attr in (
            ("gd", "gd_search_box"),
            ("local", "local_search_box"),
            ("batch", "batch_search_box"),
            ("queue", "queue_search_box"),
        ):
            win.set_mode(mode_name)
            app.processEvents()
            box = getattr(win, attr)
            pos = box.mapTo(win, QPoint(0, 0))
            rects.append((pos.x(), pos.y(), box.width(), box.height()))
        assert len(set(rects)) == 1, f"Search box jumped across modes: {rects}"
        win.set_mode("gd")
        app.processEvents()
        gd_y_expanded = win.gd_search_box.mapTo(win, QPoint(0, 0)).y()
        win.toggle_sidebar(animate=False)
        app.processEvents()
        assert win.gd_search_box.mapTo(win, QPoint(0, 0)).y() == gd_y_expanded
        assert win.gd_search_box.mapTo(win, QPoint(0, 0)).x() == win.nav_sidebar.width() + 12
        win.toggle_sidebar(animate=False)
        app.processEvents()

        # 3. Tables disable word wrap, keep 來源/版本 unclipped at 14px, and allow resizing 歌曲 column
        for tbl in (win.candidate_table, win.batch_table, win.queue_table):
            assert tbl.wordWrap() is False
        t1 = GDTrack(id="1", name="Starboy (Explicit)", artists=["The Weeknd"], album="Starboy", pic_id="", lyric_id="", source="netease")
        t2 = GDTrack(id="2", name="Starboy (Live)", artists=["The Weeknd"], album="Live", pic_id="", lyric_id="", source="joox", is_variant_penalized=True)
        win.populate_candidates([t1, t2])
        app.processEvents()

        f14 = QFont(win.candidate_table.font())
        f14.setPixelSize(14)
        fm14 = QFontMetrics(f14)
        assert win.candidate_table.columnWidth(1) >= fm14.horizontalAdvance("網易雲") + 20
        assert win.candidate_table.columnWidth(2) >= fm14.horizontalAdvance("錄音室原版") + 20
        assert win.candidate_table.columnWidth(3) >= fm14.horizontalAdvance("24-bit FLAC") + 20
        assert win.candidate_table.horizontalHeader().sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive
        # Attempting to crush col 1 below its single-line minimum clamps back up
        min_src_w = win._cand_col_layout.min_width_for(1)
        win.candidate_table.setColumnWidth(1, 20)
        app.processEvents()
        assert win.candidate_table.columnWidth(1) >= min_src_w
        # Widening song column 0 succeeds without shrinking col 1/2/3 below minimum, and shrinking snaps right edge flush (zero blank gap)
        w1_before = win.candidate_table.columnWidth(1)
        w2_before = win.candidate_table.columnWidth(2)
        w3_before = win.candidate_table.columnWidth(3)
        win.candidate_table.setColumnWidth(0, 360)
        app.processEvents()
        assert win.candidate_table.columnWidth(0) == 360
        assert win.candidate_table.columnWidth(1) == w1_before
        assert win.candidate_table.columnWidth(2) == w2_before
        assert win.candidate_table.columnWidth(3) == w3_before
        win.candidate_table.setColumnWidth(0, 180)
        app.processEvents()
        vp_w = win.candidate_table.viewport().width()
        total_cols_w = sum(win.candidate_table.columnWidth(c) for c in range(win.candidate_table.columnCount()))
        assert total_cols_w >= vp_w, f"Trailing blank gap on right: total={total_cols_w} < vp={vp_w}"
        # At standard desktop width (all 4 single-line columns fit), shrinking col 0 or rightmost col 3 snaps right edge flush
        win.resize(1360, 760)
        app.processEvents()
        win.candidate_table.setColumnWidth(0, 180)
        app.processEvents()
        assert sum(win.candidate_table.columnWidth(c) for c in range(win.candidate_table.columnCount())) == win.candidate_table.viewport().width()
        win.candidate_table.setColumnWidth(3, win._cand_col_layout.min_width_for(3))
        app.processEvents()
        assert sum(win.candidate_table.columnWidth(c) for c in range(win.candidate_table.columnCount())) == win.candidate_table.viewport().width()

        # Candidate quality column starts as '—', fills probed tracks (24-bit / downgraded / unavailable), shows downgrade note, and hides cleanly in local mode
        assert win.candidate_table.item(0, 3).text() == "—"
        assert win.candidate_table.item(1, 3).text() == "—"
        t1_probed = GDTrack(
            id="1",
            name="Starboy (Explicit)",
            artists=["The Weeknd"],
            album="Starboy",
            pic_id="",
            lyric_id="",
            source="netease",
            audio_url="https://example.invalid/ne.mp3",
            quality=AudioQualityInfo(
                is_flac=False,
                total_bytes=9_000_000,
                reported_br=320,
                extension=".mp3",
                downgraded_from_br=999,
            ),
        )
        t2_failed = GDTrack(
            id="2",
            name="Starboy (Live)",
            artists=["The Weeknd"],
            album="Live",
            pic_id="",
            lyric_id="",
            source="joox",
            is_variant_penalized=True,
            audio_url="",
            quality=None,
        )
        title_y_before = win.title_edit.mapTo(win, QPoint(0, 0)).y()
        win.apply_bundle_to_ui(
            TrackBundle(
                selected_track=t1_probed,
                probed_counterparts=[t1_probed, t2_failed],
                selection_note="網易雲 目標音質（24-bit 無損）無可用檔案，已自動降階為 MP3 · 8.6 MiB",
            )
        )
        app.processEvents()
        assert win.candidate_table.item(0, 3).text() == "320K MP3"
        assert win.candidate_table.item(1, 3).text() == "無串流"
        assert "已降階" in win.quality_badge.text()
        assert win.toast._banner.isVisible() is True
        assert "已降階" in win.toast._label.text()
        # Floating toast + inline badge never shifts inspector form layout vertically
        assert win.title_edit.mapTo(win, QPoint(0, 0)).y() == title_y_before
        win.set_mode("local")
        app.processEvents()
        assert win.candidate_table.isColumnHidden(3) is True
        assert sum(win.candidate_table.columnWidth(c) for c in range(3)) == win.candidate_table.viewport().width()
        win.set_mode("gd")
        app.processEvents()
        assert win.candidate_table.isColumnHidden(3) is False
        assert win.candidate_table.item(0, 3).text() == "320K MP3"

        # CloseConfirmDialog radio buttons and checkbox share identical left alignment
        from music_toolbox.ui.dialogs import CloseConfirmDialog

        close_dlg = CloseConfirmDialog(win._palette, parent=win)
        close_dlg.show()
        app.processEvents()
        try:
            x_prompt = close_dlg.prompt_label.mapTo(close_dlg, QPoint(0, 0)).x()
            x_tray = close_dlg.tray_radio.mapTo(close_dlg, QPoint(0, 0)).x()
            x_exit = close_dlg.exit_radio.mapTo(close_dlg, QPoint(0, 0)).x()
            x_rem = close_dlg.remember_cb.mapTo(close_dlg, QPoint(0, 0)).x()
            assert x_prompt == x_tray == x_exit == x_rem
        finally:
            close_dlg.close()

        # 4. Search loading skeleton shows on stack index 2 and restores cleanly on finish / abort
        blocker = threading.Event()
        monkeypatch.setattr(win, "_load_candidate_bundle", lambda _tr: None)
        monkeypatch.setattr(win.pipeline, "search_gd", lambda *a, **kw: (blocker.wait(1.0), [t1])[1])
        win._start_search("Starboy", "auto")
        app.processEvents()
        assert win.cand_table_wrap.stack.currentIndex() == 2
        assert win.cand_filter_bar.isVisible() is False
        blocker.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and win.cand_table_wrap.stack.currentIndex() == 2:
            app.processEvents()
            time.sleep(0.02)
        assert win.cand_table_wrap.stack.currentIndex() == 1
        assert win.cand_filter_bar.isVisible() is True

        # 5. GD Search and Local Repair do NOT share candidate list or inspector state
        win.populate_candidates([t1, t2])
        win.apply_bundle_to_ui(TrackBundle(selected_track=t1, cover=_make_cover()))
        app.processEvents()
        assert win.candidate_table.rowCount() == 2
        assert win.title_edit.text() == "Starboy (Explicit)"

        # Switching to local mode shows clean local empty state instead of GD search results
        win.set_mode("local")
        app.processEvents()
        assert win.candidate_table.rowCount() == 0
        assert win.cand_table_wrap.stack.currentIndex() == 0
        assert win.cand_table_wrap.title_label.text() == "選擇或拖放音檔"
        assert win.cand_filter_bar.isVisible() is False
        assert win.title_edit.text() == ""
        assert win.export_btn.isEnabled() is False

        # Switching back to GD restores GD results and inspector intact
        win.set_mode("gd")
        app.processEvents()
        assert win.candidate_table.rowCount() == 2
        assert win.cand_table_wrap.stack.currentIndex() == 1
        assert win.title_edit.text() == "Starboy (Explicit)"

        # Loading a local file keeps its own separate candidates & inspector when round-tripping GD <-> Local
        dummy_local = tmp_path / "Artist - Local Song.mp3"
        dummy_local.write_bytes(b"")
        t_local = GDTrack(id="loc1", name="Local Song", artists=["Artist"], album="Local Alb", pic_id="", lyric_id="", source="joox")
        monkeypatch.setattr(win.pipeline, "search_gd", lambda *a, **kw: [t_local])
        win.load_local_file(dummy_local)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and win._searching_mode is not None:
            app.processEvents()
            time.sleep(0.02)
        win.apply_bundle_to_ui(TrackBundle(selected_track=t_local, local_audio_path=dummy_local))
        app.processEvents()
        assert win.candidate_table.rowCount() == 1
        assert win.title_edit.text() == "Local Song"

        win.set_mode("gd")
        app.processEvents()
        assert win.candidate_table.rowCount() == 2
        assert win.title_edit.text() == "Starboy (Explicit)"

        win.set_mode("local")
        app.processEvents()
        assert win.candidate_table.rowCount() == 1
        assert win.title_edit.text() == "Local Song"

        # 6. Batch cancel preserves folder/ready items, auto-unchecks unfinished, updates output count, resumes cleanly, & preserves rescan state
        batch_dir = tmp_path / "BatchAlbum"
        batch_dir.mkdir()
        sub_dir = batch_dir / "Disc2"
        sub_dir.mkdir()
        f1 = batch_dir / "Artist - Track 1.flac"
        f2 = batch_dir / "Artist - Track 2.flac"
        f3 = batch_dir / "Artist - Track 3.flac"
        f4 = sub_dir / "Artist - Bonus.flac"
        for fp in (f1, f2, f3, f4):
            fp.write_bytes(b"fLaC")

        win.load_batch_folder(batch_dir)
        app.processEvents()
        assert win.export_btn.text() == "批量輸出 (3)"
        assert win.batch_match_btn.text() == "自動匹配"
        assert win.pick_folder_btn.objectName() == "PrimaryButton"
        assert win.batch_match_btn.objectName() == "IconToolBtn"
        assert win.batch_select_all_btn.text() == "全選"
        assert win.batch_select_all_btn.isChecked() is True

        # Simulate 1 matched (with original year/track preserved), 1 in-flight matching, 1 pending -> user cancels
        b1 = TrackBundle(
            selected_track=GDTrack(id="b1", name="Track 1", artists=["Artist"], album="Album", pic_id="", lyric_id="", source="joox"),
            local_audio_path=f1,
            original_meta={"track_number": "1", "year": "2023", "album_artist": "Artist"},
        )
        win.pipeline._populate_batch_item_from_bundle(win._batch_items[0], b1)
        assert win._batch_items[0].edited_track_number == "1"
        assert win._batch_items[0].edited_year == "2023"
        assert win._batch_items[0].edited_album_artist == "Artist"
        win._batch_items[1].status = "匹配中..."

        win._handle_batch_cancelled("batch_match")
        app.processEvents()
        assert win._batch_folder == batch_dir
        assert [it.checked for it in win._batch_items] == [True, False, False]
        assert [it.status for it in win._batch_items] == ["已備妥", "待處理", "待處理"]
        assert win.export_btn.text() == "批量輸出 (1)"
        assert win.batch_match_btn.text() == "繼續匹配"

        # Toggling recursive preserves existing matched item & checked states while appending subfolder files
        win.batch_recursive_cb.setChecked(True)
        app.processEvents()
        assert len(win._batch_items) == 4
        assert win._batch_items[0].bundle is b1
        assert win._batch_items[0].status == "已備妥"
        assert win._batch_items[0].checked is True
        assert win._batch_items[1].checked is False
        assert win._batch_items[3].audio_path == f4

        # Clicking 繼續匹配 resumes ONLY remaining pending items without overwriting ready item 0
        resumed_paths: list[Path] = []

        def fake_resume(items, **kwargs):
            for it in items:
                if it.checked and it.bundle is None:
                    resumed_paths.append(it.audio_path)
                    win.pipeline._populate_batch_item_from_bundle(
                        it,
                        TrackBundle(
                            selected_track=GDTrack(id=it.audio_path.stem, name=it.audio_path.stem, artists=["Artist"], album="Album", pic_id="", lyric_id="", source="joox"),
                            local_audio_path=it.audio_path,
                        ),
                    )
            return (len(resumed_paths), 0)

        monkeypatch.setattr(win.pipeline, "run_batch_match", fake_resume)
        win._trigger_batch_match()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and win._workers.is_busy():
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        assert f1 not in resumed_paths
        assert set(resumed_paths) == {f2, f3, f4}
        assert win.export_btn.text() == "批量輸出 (4)"
        assert win.batch_match_btn.text() == "自動匹配"
        assert win.batch_match_btn.objectName() == "IconToolBtn"

        # Queue cancel resets stuck in-flight status cleanly
        q_item = GDQueueItem(track=t1, status="下載中...", speed_bps=123456.0)
        win._gd_queue = [q_item]
        win._handle_queue_cancelled()
        assert q_item.status == "已取消"
        assert q_item.speed_bps == 0.0
    finally:
        win._quit_completely()


def test_gd_sources_quality_tiers_centering_accent_and_dialogs(tmp_path: Path, monkeypatch) -> None:
    """Verify GD 3-mode sources, legacy custom fallback, 5-tier quality sync, centered cells, accent icons, and ThemedDialog."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from music_toolbox.config import load_settings, save_settings
    from music_toolbox.models import AppSettings, CloseBehavior, CoverArt, GDQueueItem, GDTrack
    from music_toolbox.pipeline import MusicPipeline
    from music_toolbox.ui.dialogs import (
        CloseConfirmDialog,
        CoverLightboxDialog,
        UpdateDialog,
    )
    from music_toolbox.ui.main_window import MainWindow
    from music_toolbox.ui.settings_dialog import SettingsDialog
    from music_toolbox.ui.widgets import (
        ROLE_ICON_COLOR,
        ThemedDialog,
    )

    # 1. Config persistence, legacy custom-mode fallback to auto, & effective_strict_24bit semantics
    cfg_path = tmp_path / "settings.json"
    s0 = AppSettings(
        output_dir=str(tmp_path / "out"),
        gd_source_mode="custom",
        gd_audio_br=320,
        strict_24bit_only=True,
    )
    assert s0.effective_strict_24bit is False
    assert AppSettings(strict_24bit_only=True, gd_audio_br=999).effective_strict_24bit is True
    save_settings(s0, path=cfg_path)
    loaded = load_settings(path=cfg_path)
    assert loaded.gd_source_mode == "auto"
    assert loaded.gd_audio_br == 320
    assert loaded.effective_strict_24bit is False

    # 2. Pipeline resolve_search_sources & target_br propagation
    pipe = MusicPipeline(settings=loaded)
    assert pipe.resolve_search_sources("auto") == ["joox", "netease"]
    assert pipe.resolve_search_sources("joox") == ["joox"]
    assert pipe.resolve_search_sources("netease") == ["netease"]
    assert pipe.resolve_search_sources("custom") == ["joox", "netease"]

    seen_brs: list[int] = []

    def fake_probe_track(track, *, br=999, cancel_event=None, wait_cb=None):
        seen_brs.append(int(br))
        return track

    monkeypatch.setattr(pipe.gd_client, "probe_track_audio", fake_probe_track)
    t_jx_probe = GDTrack(
        id="jx0",
        name="群青",
        artists=["YOASOBI"],
        album="群青",
        pic_id="",
        lyric_id="",
        source="joox",
    )
    t_bili = GDTrack(
        id="bv1",
        name="群青",
        artists=["YOASOBI"],
        album="群青",
        pic_id="",
        lyric_id="",
        source="bilibili",
    )
    pipe.resolve_best_version(t_jx_probe, [t_jx_probe], strict_24bit=True)
    assert seen_brs == [320]
    pipe.close()

    # 3. All 4 modal dialogs share a single ThemedDialog base class
    for dlg_cls in (
        CoverLightboxDialog,
        UpdateDialog,
        CloseConfirmDialog,
        SettingsDialog,
    ):
        assert issubclass(dlg_cls, ThemedDialog)

    # 4. GUI checks: 3-mode source selector, SettingsDialog sync, MainWindow toolbar/pills, centering, accent icons, close restore
    app = QApplication.instance() or QApplication([])
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        strict_24bit_only=True,
        gd_audio_br=999,
        close_behavior=CloseBehavior.EXIT,
    )
    win = MainWindow(settings=settings, settings_path=tmp_path / "win_settings.json")
    try:
        win.resize(1200, 760)
        win.show()
        app.processEvents()

        assert [win.source_combo.itemText(i) for i in range(win.source_combo.count())] == ["智慧擇優", "JOOX", "網易雲"]

        # SettingsDialog quality <-> strict_24bit mutual sync
        s_dlg = SettingsDialog(win.settings, parent=win)
        assert [s_dlg.gd_source_mode_combo.itemText(i) for i in range(s_dlg.gd_source_mode_combo.count())] == [
            "智慧擇優",
            "JOOX",
            "網易雲",
        ]
        assert s_dlg.strict_24bit_cb.isChecked() is True
        s_dlg.gd_quality_combo.setCurrentIndex(s_dlg.gd_quality_combo.findData(320))
        app.processEvents()
        assert s_dlg.strict_24bit_cb.isChecked() is False
        s_dlg.strict_24bit_cb.setChecked(True)
        app.processEvents()
        assert int(s_dlg.gd_quality_combo.currentData()) == 999
        s_dlg.close()

        # MainWindow toolbar gd_quality_combo <-> 24-bit guard sync
        assert win.settings.effective_strict_24bit is True
        win.gd_quality_combo.setCurrentIndex(win.gd_quality_combo.findData(192))
        app.processEvents()
        assert win.settings.gd_audio_br == 192
        assert win.settings.strict_24bit_only is False
        assert win.status_24bit_pill.property("active") == "false"

        win._toggle_24bit_guard()
        app.processEvents()
        assert win.settings.strict_24bit_only is True
        assert win.settings.gd_audio_br == 999
        assert int(win.gd_quality_combo.currentData()) == 999
        assert win.status_24bit_pill.property("active") == "true"

        # Dynamic source filter pills + centered 來源 / 版本 cells
        t_jx = GDTrack(id="jx1", name="Song A", artists=["Artist"], album="Alb", pic_id="", lyric_id="", source="joox")
        win.populate_candidates([t_jx, t_bili])
        app.processEvents()
        assert win.candidate_table.item(0, 1).textAlignment() == int(Qt.AlignmentFlag.AlignCenter)
        assert win.candidate_table.item(0, 2).textAlignment() == int(Qt.AlignmentFlag.AlignCenter)
        assert win.candidate_table.item(1, 1).text() == "B 站"

        # Batch table: centered 歌詞 / 狀態 cells + accent icon color for imported songs
        b_dir = tmp_path / "BatchTheme"
        b_dir.mkdir()
        (b_dir / "Artist - Track.flac").write_bytes(b"fLaC")
        win.load_batch_folder(b_dir)
        app.processEvents()
        assert win.batch_table.item(0, 1).data(ROLE_ICON_COLOR) == "accent"
        assert win.batch_table.item(0, 2).textAlignment() == int(Qt.AlignmentFlag.AlignCenter)
        assert win.batch_table.item(0, 3).textAlignment() == int(Qt.AlignmentFlag.AlignCenter)

        # Queue table: centered 音源/音質 & 時間 cells + accent icon color for pending item
        win._gd_queue = [GDQueueItem(track=t_jx, status="排隊中")]
        win._refresh_queue_table()
        app.processEvents()
        assert win.queue_table.item(0, 0).data(ROLE_ICON_COLOR) == "accent"
        assert win.queue_table.item(0, 1).textAlignment() == int(Qt.AlignmentFlag.AlignCenter)
        assert win.queue_table.item(0, 4).textAlignment() == int(Qt.AlignmentFlag.AlignCenter)

        # Close prompt brings background/minimized window to foreground before exec()
        from music_toolbox.ui import main_window as mw_mod

        front_calls: list[object] = []
        monkeypatch.setattr(win, "isActiveWindow", lambda: False)
        monkeypatch.setattr(mw_mod, "bring_window_to_front", lambda w: front_calls.append(w))
        monkeypatch.setattr(CloseConfirmDialog, "exec", lambda self: CloseConfirmDialog.DialogCode.Rejected)
        assert win._prompt_close_behavior(has_active_task=False, show_remember=True) == (None, False)
        assert win in front_calls
    finally:
        win._quit_completely()
        app.processEvents()

        app.processEvents()

