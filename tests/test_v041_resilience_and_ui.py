"""Comprehensive tests for v0.4.1 resilience, auto-update migration, inspector redesign, scrollbars & per-tab retries."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

import music_toolbox.lyrics_service as lyr_svc
from music_toolbox.audio_player import format_mmss_hundredths
from music_toolbox.config import (
    SETTINGS_SCHEMA_VERSION,
    load_settings,
    migrate_settings_dict,
    save_settings,
)
from music_toolbox.gd_client import GDClient, GDServiceUnavailableError, RateLimiter
from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.models import (
    AppSettings,
    AudioQualityInfo,
    CloseBehavior,
    CoverArt,
    GDQueueItem,
    GDTrack,
    LyricResult,
    LyricsStyle,
)
from music_toolbox.pipeline import MusicPipeline
from music_toolbox.tagger import embed_all_metadata, extract_embedded_cover
from music_toolbox.ui.dialogs import UpdateDialog
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.quota_widgets import ApiQuotaCapsule
from music_toolbox.ui.settings_dialog import SettingsDialog
from music_toolbox.ui.theme import build_app_qss
from music_toolbox.ui.widgets import RoundedProgressBar, RoundedSlider
from music_toolbox.updater import ReleaseInfo


def _get_app() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def _make_minimal_wav(path: Path) -> None:
    import struct
    import wave

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(struct.pack("<hh", 0, 0) * 4410)


def test_legacy_v1_auto_update_migration_enables_once_and_respects_v2_opt_out(tmp_path: Path) -> None:
    assert SETTINGS_SCHEMA_VERSION >= 2

    # Legacy v1 payload from <= v0.2.4 with check_update_on_startup=False upgrades once to True
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(
        json.dumps({"schema_version": 1, "check_update_on_startup": False}),
        encoding="utf-8",
    )
    loaded = load_settings(path=cfg_path)
    assert loaded.check_update_on_startup is True

    # Explicit opt-out saved at schema v2 is permanently respected on reload
    save_settings(AppSettings(output_dir=str(tmp_path / "out"), check_update_on_startup=False), path=cfg_path)
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == SETTINGS_SCHEMA_VERSION
    assert raw["check_update_on_startup"] is False
    reloaded = load_settings(path=cfg_path)
    assert reloaded.check_update_on_startup is False

    # Direct migrate_settings_dict check
    v2_kept = migrate_settings_dict({"schema_version": 2, "check_update_on_startup": False})
    assert v2_kept["check_update_on_startup"] is False


def test_gd_outage_fast_fail_partial_source_rescue_and_queue_pause(monkeypatch) -> None:
    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _d, _c=None: None))

    # 1. Partial source outage: joox 503 -> netease 200 succeeds cleanly and records partial failure
    def partial_handler(request: httpx.Request) -> httpx.Response:
        src = request.url.params.get("source")
        if src == "joox":
            return httpx.Response(503, text="<html>503 Service Temporarily Unavailable</html>", request=request)
        return httpx.Response(
            200,
            json=[{"id": "10", "name": "群青", "artist": ["YOASOBI"], "album": "THE BOOK", "pic_id": "p", "source": "netease"}],
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(partial_handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api)
    try:
        tracks = client.search_sources("群青", ["joox", "netease"])
        assert len(tracks) == 1
        assert tracks[0].source == "netease"
        assert len(client.last_partial_failures) == 1
        assert client.last_partial_failures[0][0] == "joox"
    finally:
        client.close()

    # 2. Full host 503 outage: fast-fail with human-readable Chinese error, trips offline health & short-circuits 3rd source
    seen_sources: list[str] = []
    health_events: list[tuple[str, str]] = []

    def outage_handler(request: httpx.Request) -> httpx.Response:
        seen_sources.append(str(request.url.params.get("source") or ""))
        return httpx.Response(503, text="<html>503 Service Temporarily Unavailable</html>", request=request)

    api2 = httpx.Client(transport=httpx.MockTransport(outage_handler))
    client2 = GDClient(min_interval_sec=0.0, api_client=api2, cdn_client=api2)
    client2.add_health_listener(lambda st, rsn: health_events.append((st, rsn)))
    try:
        try:
            client2.search_sources("Starboy", ["joox", "netease", "kuwo"])
            raise AssertionError("Expected GDServiceUnavailableError")
        except GDServiceUnavailableError as exc:
            assert "503" in str(exc)
            assert "developer.mozilla.org" not in str(exc)
            assert "api.php" not in str(exc)

        # joox retried once (2 calls), netease tried once (1 call), kuwo skipped by short-circuit!
        assert "kuwo" not in seen_sources
        assert len(seen_sources) == 3
        assert client2.get_service_health()[0] == "offline"
        assert any(st == "offline" for st, _ in health_events)

        # Queue pauses after 2 consecutive outages leaving 3rd item untouched
        pipe = MusicPipeline(settings=AppSettings(), gd_client=client2)
        items = [
            GDQueueItem(track=GDTrack(id=str(i), name=f"Song {i}", artists=["A"], album="B", pic_id="", lyric_id="", source="netease"), candidates=[])
            for i in range(3)
        ]
        ok, failed = pipe.run_gd_queue_export(items)
        assert ok == 0 and failed == 2
        assert items[2].status == "待下載"
    finally:
        client2.close()


def test_local_fallback_loads_lddc_lyrics_and_embedded_cover_when_gd_fails(tmp_path: Path, monkeypatch) -> None:
    wav_path = tmp_path / "YOASOBI - 群青.wav"
    _make_minimal_wav(wav_path)
    cov_bytes = make_solid_image_bytes(64, 64, (220, 60, 120), fmt="JPEG")
    embed_all_metadata(
        wav_path,
        wav_path,
        title="群青",
        artist="YOASOBI",
        album="THE BOOK",
        lyrics="",
        cover=CoverArt(data=cov_bytes, mime="image/jpeg", width=64, height=64),
    )
    extracted = extract_embedded_cover(wav_path)
    assert extracted is not None and extracted.width == 64

    fake_lyr = LyricResult(
        text="[00:01.000]嗚呼 いつもの様に\n",
        source_label="網易雲（逐行原文）",
        is_verbatim=False,
        raw_source="NE",
        match_score=95.0,
        track_summary="YOASOBI - 群青",
        short_source="網易雲",
    )
    monkeypatch.setattr("music_toolbox.pipeline.fetch_best_lyrics", lambda *a, **kw: (fake_lyr, [fake_lyr]))

    def outage_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="503", request=request)

    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _d, _c=None: None))
    api = httpx.Client(transport=httpx.MockTransport(outage_handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api)
    pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out")), gd_client=client)
    try:
        # Batch auto-match falls back to LDDC lyrics + embedded cover instead of failing when GD is 503
        bundle = pipe.prepare_local_file_auto(wav_path)
        assert bundle.local_audio_path == wav_path
        assert bundle.lyrics is not None
        assert "いつもの様に" in bundle.lyrics.text
        assert bundle.cover is not None
    finally:
        client.close()


def test_lyric_source_cooldown_skips_broken_source_and_resets_on_force_refresh(monkeypatch) -> None:
    lyr_svc.reset_lyric_source_health()
    calls: dict[lyr_svc.Source, int] = {}

    def fake_search(src, kw, stype, page=1):
        calls[src] = calls.get(src, 0) + 1
        if src == lyr_svc.Source.QM:
            raise RuntimeError("QM timeout")
        return []

    monkeypatch.setattr(lyr_svc, "search", fake_search)
    # 2 consecutive QM exceptions trigger cooldown
    for _ in range(2):
        lyr_svc._search_and_fetch_source(
            lyr_svc.Source.QM, "Song", ["Artist"], "", None, LyricsStyle.LINE_LRC, 3, "Song", "Artist", ""
        )
    assert lyr_svc._is_lyric_source_cooled_down(lyr_svc.Source.QM) is True

    # force_refresh resets cooldown cleanly
    lyr_svc.reset_lyric_source_health()
    assert lyr_svc._is_lyric_source_cooled_down(lyr_svc.Source.QM) is False


def test_inspector_redesign_scrollbars_progress_bars_settings_copy_and_tab_retries(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    qss = build_app_qss(is_dark=True, preset="nord", accent_hex="#FFAAFF")
    assert "QScrollBar:vertical" in qss
    assert "QScrollBar:horizontal" in qss
    assert "QFrame#InspectorDivider" in qss
    assert "QFrame#LyricsCard" in qss
    assert "QFrame#LyricsModeSegment" in qss

    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        theme_mode="dark",
        theme_preset="nord",
        accent_color="#FFAAFF",
        adaptive_accent=False,
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    win = MainWindow(settings, settings_path=tmp_path / "settings.json", tasks_path=tmp_path / "tasks.json")
    try:
        win.resize(1280, 820)
        win.show()
        app.processEvents()

        # 1. Inspector section divider sits between preview_bar and lyric controls
        assert win.preview_bar.y() < win.inspector_section_divider.y() < win.lyric_combo.y()

        # 2. Redesigned lyrics control rows align flush on the right edge (refetch+save == offset_spin)
        assert win.lyric_offset_spin.width() == 110
        assert win.refetch_lyrics_btn.width() == 52
        assert win.save_lyrics_btn.width() == 52
        assert abs(win.save_lyrics_btn.geometry().right() - win.lyric_offset_spin.geometry().right()) <= 1
        assert abs(win.refetch_lyrics_btn.geometry().left() - win.lyric_offset_spin.geometry().left()) <= 1

        # 3. Mode switcher sits inside LyricsCard at top-right above preview/editor content
        assert win.lyrics_view.card_frame.isAncestorOf(win.lyrics_view.preview_btn)
        assert win.lyrics_view.card_frame.isAncestorOf(win.lyrics_view.edit_btn)
        btn_pos = win.lyrics_view.edit_btn.mapTo(win.lyrics_view.card_frame, win.lyrics_view.edit_btn.rect().topRight())
        stack_top = win.lyrics_view.stack.mapTo(win.lyrics_view.card_frame, win.lyrics_view.stack.rect().topLeft()).y()
        assert btn_pos.y() < stack_top
        assert btn_pos.x() > win.lyrics_view.card_frame.width() // 2

        # 4. Uniform 8px slim progress bar height across status bar, queue stage bar, and update dialog
        assert win.progress_bar.height() == 8
        assert win.queue_stage_bar.progress_bar.height() == 8
        upd = UpdateDialog(
            ReleaseInfo(version="0.9.0", tag_name="v0.9.0", title="v0.9.0", body="test", html_url="", asset_name="a.zip", asset_url="https://example.com/a.zip"),
            win._palette,
            parent=win,
        )
        assert upd.progress_bar.height() == 8
        upd.close()

        # 5. ApiQuotaCapsule reflects offline state & emits retry_requested on click
        clicked = []
        cap = ApiQuotaCapsule()
        cap.retry_requested.connect(lambda: clicked.append(True))
        cap.set_service_health("offline", "HTTP 503 暫時維護")
        assert cap.visual_state == "offline"
        assert cap.label.text() == "GD 異常"
        QTest.mouseClick(cap, Qt.MouseButton.LeftButton)
        assert clicked == [True]
        cap.close()

        # 6. Per-tab retry buttons exist on all 4 tabs and GD search failure shows CTA instead of blocking QMessageBox
        warn_popups: list[str] = []
        monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *_a, **_kw: warn_popups.append("warn")))
        win.search_input.setText("Starboy")
        win._last_gd_search = ("track", "Starboy", "auto")
        win._on_search_failed("GD API 暫時無法連線（HTTP 503）", target_mode="gd")
        assert warn_popups == []
        assert win.gd_retry_btn.isEnabled() is True
        assert win.cand_table_wrap.cta_btn.isVisible() is True
        assert win.cand_table_wrap.cta_btn.text() == "重試搜尋"
        assert hasattr(win, "local_retry_btn")
        assert hasattr(win, "batch_retry_failed_btn")
        assert hasattr(win, "queue_retry_failed_btn")

        # 7. SettingsDialog removes redundant descriptions and uses SettingTitle/SettingDesc hierarchy
        dlg = SettingsDialog(win.settings, parent=win)
        desc_texts = [lbl.text() for lbl in dlg.findChildren(type(win.status_label)) if lbl.objectName() == "SettingDesc"]
        assert "預設查詢 JOOX 與網易雲，亦可自訂其他音源" not in desc_texts
        assert "輸出音訊時一併儲存外掛 .lrc 檔" not in desc_texts
        assert "桌面音訊下載與標籤歌詞整合工具" not in desc_texts
        dlg.close()
    finally:
        win._quit_completely()


def test_v041_rounded_bars_transport_player_seek_guard_footer_progress_and_status_seps(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    assert format_mmss_hundredths(0.0) == "00:00.00"
    assert format_mmss_hundredths(248.05) == "04:08.05"
    assert format_mmss_hundredths(65.999) == "01:06.00"

    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        theme_mode="dark",
        theme_preset="nord",
        accent_color="#FFAAFF",
        adaptive_accent=False,
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    win = MainWindow(settings, settings_path=tmp_path / "settings.json", tasks_path=tmp_path / "tasks.json")
    try:
        win.resize(1280, 820)
        win.show()
        app.processEvents()

        # 1. Rounded custom widgets used for all progress bars & sliders
        assert isinstance(win.progress_bar, RoundedProgressBar)
        assert isinstance(win.status_progress_bar, RoundedProgressBar)
        assert isinstance(win.queue_stage_bar.progress_bar, RoundedProgressBar)
        assert isinstance(win.api_quota_capsule.bar, RoundedProgressBar)
        assert isinstance(win.preview_slider, RoundedSlider)
        assert isinstance(win.preview_volume_slider, RoundedSlider)

        # Paint sanity across determinate & indeterminate states
        for val in (0, 1, 50, 100):
            win.progress_bar.setRange(0, 100)
            win.progress_bar.setValue(val)
            win.progress_bar.grab()
        win.progress_bar.setRange(0, 0)
        win.progress_bar.grab()
        win.progress_bar.setRange(0, 100)
        win.progress_bar.setValue(0)
        win.preview_slider.setValue(450)
        win.preview_slider.grab()
        win.preview_volume_slider.grab()

        # 2. Progress bar + percentage sits inside inspector_footer to the left of export_btn, with status fallback in Queue mode
        assert win.inspector_footer.isAncestorOf(win.progress_bar)
        assert win.inspector_footer.isAncestorOf(win.progress_pct_label)
        win._sync_progress_widgets(42, 100)
        win._set_busy(True, "下載中...")
        app.processEvents()
        assert win.progress_bar.isVisible() is True
        assert win.progress_pct_label.isVisible() is True
        assert win.progress_pct_label.text() == "42%"
        assert win.footer_cancel_btn.isVisible() is True
        assert win.status_progress_wrap.isVisible() is False
        assert win._status_cancel_sep.isVisible() is False
        pbar_right = win.progress_bar.mapTo(win.inspector_footer, win.progress_bar.rect().topRight()).x()
        pct_right = win.progress_pct_label.mapTo(win.inspector_footer, win.progress_pct_label.rect().topRight()).x()
        exp_left = win.export_btn.mapTo(win.inspector_footer, win.export_btn.rect().topLeft()).x()
        assert pbar_right < pct_right < exp_left

        # Queue mode preserves right inspector; collapsing inspector falls back to status_progress_wrap
        win.set_mode("queue")
        app.processEvents()
        assert win.inspector_pane.isVisible() is True
        win._inspector_hidden_by_user = True
        win._sync_progress_visibility(True)
        app.processEvents()
        assert win.status_progress_wrap.isVisible() is True
        assert win.status_progress_pct_label.text() == "42%"
        assert win._status_prog_sep.isVisible() is True
        win._inspector_hidden_by_user = False

        win.set_mode("gd")
        win._set_busy(False, "已就緒")
        app.processEvents()
        assert win.progress_bar.isVisible() is False
        assert win.status_progress_wrap.isVisible() is False
        assert win._status_cancel_sep.isVisible() is False

        # 3. Minimal icon-only transport bar (no text) + head/tail 2-decimal timestamps
        assert win.preview_play_btn.text() == ""
        assert win.copy_url_btn.text() == ""
        assert win.preview_elapsed_label.text() == "00:00.00"
        assert win.preview_total_label.text() == "00:00.00"
        el_right = win.preview_elapsed_label.geometry().right()
        sl_left = win.preview_slider.geometry().left()
        sl_right = win.preview_slider.geometry().right()
        tot_left = win.preview_total_label.geometry().left()
        assert el_right <= sl_left and sl_right <= tot_left

        # 4. Anti-bounce seek protection: stale poll after release cannot pull slider backward
        sought: list[float] = []
        monkeypatch.setattr(win.audio_player, "seek", lambda sec: sought.append(sec))
        win.audio_player._state = "playing"
        win._update_preview_source("https://example.com/a.flac", 200.0)
        win.audio_player._state = "playing"
        win._on_preview_slider_pressed()
        win.preview_slider.setValue(600)  # 120.00s
        win._on_preview_slider_moved(600)
        assert win.preview_elapsed_label.text() == "02:00.00"
        win._on_preview_slider_released()
        assert sought == [120.0]
        assert win.preview_slider.value() == 600
        # Stale pre-seek position arrives from backend -> suppressed!
        win._on_preview_position_changed(15.0, 200.0)
        assert win.preview_slider.value() == 600
        assert win.preview_elapsed_label.text() == "02:00.00"
        # Real position near target arrives -> clears lock and resumes tracking!
        win._on_preview_position_changed(120.4, 200.0)
        assert abs(win.preview_slider.value() - 602) <= 1
        assert win.preview_elapsed_label.text() == "02:00.40"

        # 5. Album/playlist list stepping + repeat modes + playback_ended auto-advance
        tracks = [
            GDTrack(id=str(i), name=f"Track {i}", artists=["Artist"], album="Album", pic_id="", lyric_id=str(i), source="netease")
            for i in range(3)
        ]
        win.search_mode_bar.set_mode("album")
        win.populate_candidates(tracks)
        win.candidate_table.selectRow(0)
        assert win.preview_prev_btn.isEnabled() is True
        assert win.preview_next_btn.isEnabled() is True
        loaded_ids: list[str] = []
        monkeypatch.setattr(win, "_load_candidate_bundle", lambda tr: loaded_ids.append(tr.id))
        win._step_preview_track(1, autoplay=True)
        assert loaded_ids == ["1"]
        assert win._autoplay_after_bundle_load is True
        win._on_preview_playback_ended()  # album mode auto-advances to Track 2
        assert loaded_ids == ["1", "2"]

        win._cycle_preview_repeat()
        assert win._preview_repeat == "all"
        win._cycle_preview_repeat()
        assert win._preview_repeat == "one"
        played_urls: list[str] = []
        monkeypatch.setattr(win.audio_player, "play", lambda src: played_urls.append(src))
        win._on_preview_playback_ended()
        assert played_urls == ["https://example.com/a.flac"]

        # 6. StatusBar vertical separators exist between status items
        visible_seps = [s for s in win._status_separators if s.isVisible()]
        assert len(visible_seps) >= 6
    finally:
        win._quit_completely()


def test_gd_retry_failure_preserves_offline_and_degraded_states(monkeypatch) -> None:
    _get_app()
    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _d, _c=None: None))

    # 1. Repeated timeout / 503 failure keeps offline status and re-emits health notifications
    events: list[tuple[str, str]] = []

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    api = httpx.Client(transport=httpx.MockTransport(timeout_handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api)
    client.add_health_listener(lambda st, rsn: events.append((st, rsn)))
    try:
        try:
            client.search_sources("群青", ["joox", "netease"])
            raise AssertionError("Expected failure")
        except GDServiceUnavailableError:
            pass
        assert client.get_service_health()[0] == "offline"

        # clear_retry_cooldowns must NOT reset visible health to "ok"
        events.clear()
        client.clear_retry_cooldowns()
        assert client.get_service_health()[0] == "offline"
        assert events == []

        # Retrying check_connection while still timing out MUST return False and keep/re-notify "offline"
        ok, msg = client.check_connection()
        assert ok is False
        assert "逾時" in msg
        assert client.get_service_health()[0] == "offline"
        assert any(st == "offline" for st, _ in events)
    finally:
        client.close()

    # 2. ApiQuotaCapsule displays explicit "部分異常" on degraded and "重測中..." while checking
    cap = ApiQuotaCapsule()
    cap.set_service_health("degraded", "joox 異常")
    assert cap.visual_state == "degraded"
    assert cap.label.text() == "部分異常"
    cap.set_checking(True)
    assert cap.visual_state == "checking"
    assert cap.label.text() == "重測中..."
    cap.set_checking(False)
    assert cap.label.text() == "部分異常"
    cap.set_service_health("offline", "連線逾時")
    assert cap.label.text() == "GD 異常"
    cap.close()
