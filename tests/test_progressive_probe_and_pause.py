"""Tests for progressive quality probing, playlist cross-source rescue, quota reserve, download pause/resume, and rounded tooltips."""

from __future__ import annotations

import os
import struct
import threading
import time
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel, QToolTip

from music_toolbox.gd_client import DownloadCancelledError, GDClient, GDServiceUnavailableError, RateLimiter
from music_toolbox.matcher import audio_quality_rank, is_same_song, score_gd_candidate, strip_benign_edition
from music_toolbox.models import (
    AppSettings,
    AudioQualityInfo,
    CloseBehavior,
    GDTrack,
    LyricResult,
    TrackBundle,
)
from music_toolbox.pipeline import MusicPipeline
from music_toolbox.tagger import verify_embedded_file
from music_toolbox.task_store import load_task_queue
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.queue_controller import _queue_item_state
from music_toolbox.ui.settings_dialog import SettingsDialog
from music_toolbox.ui.theme import build_app_qss, resolve_theme_palette


def _app() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def _fake_flac_header(bits: int = 24, sr: int = 96000) -> bytes:
    b18 = (sr >> 12) & 0xFF
    b19 = (sr >> 4) & 0xFF
    b20 = ((sr & 0x0F) << 4) | ((2 - 1) << 1) | (((bits - 1) >> 4) & 0x01)
    total_samples = sr * 180
    b21 = (((bits - 1) & 0x0F) << 4) | ((total_samples >> 32) & 0x0F)
    rest = total_samples.to_bytes(5, "big")[1:]
    streaminfo = bytes([0x00, 0x00, 0x00, 0x22]) + bytes(10) + bytes([b18, b19, b20, b21]) + rest + bytes(16)
    return b"fLaC" + streaminfo


def _make_wav_bytes(frames: int = 4410) -> bytes:
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(struct.pack("<hh", 120, -120) * frames)
    return buf.getvalue()


def test_no_downgrade_same_source_editions_and_cache_protection(tmp_path: Path, monkeypatch) -> None:
    hdr16 = _fake_flac_header(bits=16, sr=44100)
    hdr24_48 = _fake_flac_header(bits=24, sr=48000)
    hdr24_96 = _fake_flac_header(bits=24, sr=96000)
    url_calls: list[tuple[str, str, int]] = []
    fail_transient = {"on": False}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music-api.gdstudio.xyz" in url:
            src = str(request.url.params.get("source") or "")
            tid = str(request.url.params.get("id") or "")
            br = int(request.url.params.get("br") or 999)
            url_calls.append((src, tid, br))
            if fail_transient["on"] and src == "joox":
                return httpx.Response(503, text="busy", request=request)
            return httpx.Response(
                200,
                json={"url": f"https://cdn.example/{src}_{tid}_{br}.flac", "br": br, "size": 45_000_000},
                request=request,
            )
        if "dead_" in url or "netease_dead_999" in url:
            return httpx.Response(404, request=request)
        if "netease_single" in url:
            return httpx.Response(
                206,
                content=hdr16,
                headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr16) - 1}/28000000"},
                request=request,
            )
        if "netease_album" in url:
            return httpx.Response(
                206,
                content=hdr24_96,
                headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr24_96) - 1}/90000000"},
                request=request,
            )
        return httpx.Response(
            206,
            content=hdr24_48,
            headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr24_48) - 1}/55000000"},
            request=request,
        )

    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _d, _c=None: None))
    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl.json")
    try:
        t_dead = GDTrack(id="dead", name="群青", artists=["YOASOBI"], album="Single", pic_id="", lyric_id="", source="netease")
        probed_dead = client.probe_track_audio(t_dead, br=999, allow_downgrade=False)
        assert probed_dead.audio_url == "" and probed_dead.quality is None
        assert url_calls == [("netease", "dead", 999)]

        url_calls.clear()
        t_ne_single = GDTrack(id="single", name="群青", artists=["YOASOBI"], album="Single", pic_id="", lyric_id="1", source="netease")
        t_ne_album = GDTrack(id="album", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="2", source="netease")
        t_jx = GDTrack(id="jx1", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="3", source="joox")
        pipe = MusicPipeline(
            settings=AppSettings(output_dir=str(tmp_path / "out"), strict_24bit_only=True, gd_probe_mode="all"),
            gd_client=client,
        )
        best, probed_list, _note = pipe.resolve_best_version(
            t_ne_single,
            [t_ne_single, t_ne_album, t_jx],
            strict_24bit=True,
            probe_mode="all",
        )
        assert best.source == "netease" and best.id == "album"
        assert best.quality is not None and best.quality.sample_rate_hz == 96000
        assert {(p.source, p.id) for p in probed_list} == {
            ("netease", "single"),
            ("netease", "album"),
            ("joox", "jx1"),
        }

        client._cache.clear()
        client.reset_service_health()
        pipe.invalidate_bundle_cache()
        fake_lyr = LyricResult(text="[00:01.000]hi\n", source_label="test", raw_source="lddc", is_verbatim=False)
        monkeypatch.setattr("music_toolbox.pipeline.fetch_best_lyrics", lambda *a, **kw: (fake_lyr, [fake_lyr]))
        monkeypatch.setattr(client, "fetch_cover_candidates", lambda *a, **kw: [])

        fail_transient["on"] = True
        b_fail = pipe.prepare_gd_bundle(t_ne_single, [t_ne_single, t_jx], probe_mode="smart")
        assert b_fail.selected_track.quality is not None and not b_fail.selected_track.quality.is_24bit_lossless

        fail_transient["on"] = False
        client.reset_service_health()
        b_ok = pipe.prepare_gd_bundle(t_ne_single, [t_ne_single, t_jx], probe_mode="smart")
        assert b_ok.selected_track.source == "joox"
        assert b_ok.selected_track.quality is not None and b_ok.selected_track.quality.is_24bit_lossless
    finally:
        client.close()


def test_cross_source_rescue_for_playlist_tracks_across_auto_netease_and_joox_modes(
    tmp_path: Path,
) -> None:
    hdr16 = _fake_flac_header(bits=16, sr=44100)
    hdr24 = _fake_flac_header(bits=24, sr=96000)
    search_sources_hit: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music-api.gdstudio.xyz" in url:
            t = request.url.params.get("types")
            src = str(request.url.params.get("source") or "")
            if t == "search":
                search_sources_hit.append(src)
                if src == "joox":
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "id": "jx_rescued",
                                "name": "群青",
                                "artist": ["YOASOBI"],
                                "album": "THE BOOK",
                                "pic_id": "p",
                                "source": "joox",
                            }
                        ],
                        request=request,
                    )
                return httpx.Response(200, json=[], request=request)
            if t == "url":
                tid = str(request.url.params.get("id") or "")
                return httpx.Response(
                    200,
                    json={"url": f"https://cdn.example/{src}_{tid}.flac", "br": 999, "size": 50_000_000},
                    request=request,
                )
        if "joox_jx_rescued" in url:
            return httpx.Response(
                206,
                content=hdr24,
                headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr24) - 1}/70000000"},
                request=request,
            )
        return httpx.Response(
            206,
            content=hdr16,
            headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr16) - 1}/25000000"},
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl.json")
    t_pl = GDTrack(id="ne1", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="ne1", source="netease")
    try:
        # 1. Default dual-source mode + single-source NetEase playlist candidate -> rescues JOOX 24-bit automatically
        pipe = MusicPipeline(
            settings=AppSettings(output_dir=str(tmp_path / "out"), gd_source_mode="auto", strict_24bit_only=True),
            gd_client=client,
        )
        best, probed, _ = pipe.resolve_best_version(t_pl, [t_pl], strict_24bit=True)
        assert search_sources_hit == ["joox"]
        assert best.source == "joox" and best.id == "jx_rescued"
        assert best.quality is not None and best.quality.is_24bit_lossless
        assert len(probed) == 2

        # 2. Explicit 'netease' mode matches playlist track's native source -> skips cross-source rescue
        search_sources_hit.clear()
        client._cache.clear()
        pipe_ne = MusicPipeline(
            settings=AppSettings(output_dir=str(tmp_path / "out"), gd_source_mode="netease", strict_24bit_only=True),
            gd_client=client,
        )
        best2, _probed2, _ = pipe_ne.resolve_best_version(t_pl, [t_pl], strict_24bit=True)
        assert search_sources_hit == []
        assert best2.source == "netease"

        # 3. Explicit 'joox' mode on a NetEase playlist track rescues onto JOOX (Option 2 playlist cross-source parity!)
        search_sources_hit.clear()
        client._cache.clear()
        pipe_jx = MusicPipeline(
            settings=AppSettings(output_dir=str(tmp_path / "out"), gd_source_mode="joox", strict_24bit_only=False),
            gd_client=client,
        )
        best3, _probed3, _ = pipe_jx.resolve_best_version(t_pl, [t_pl], strict_24bit=False)
        assert search_sources_hit == ["joox"]
        assert best3.source == "joox" and best3.id == "jx_rescued"
    finally:
        client.close()


def test_429_extended_window_patience_and_same_song_benign_matching(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda dur, _ce=None: sleeps.append(dur)))
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] <= 4:
            return httpx.Response(429, request=request)
        return httpx.Response(
            200,
            json=[{"id": "1", "name": "群青", "artist": ["YOASOBI"], "album": "THE BOOK", "pic_id": "p", "source": "netease"}],
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api)
    client.rate_limiter.burst_max = None
    try:
        tracks = client.search("群青", source="netease")
        assert len(tracks) == 1 and attempts["n"] == 5
        assert len(sleeps) == 4
        assert sum(sleeps) >= 35.0
    finally:
        client.close()

    assert strip_benign_edition("Starboy (feat. Daft Punk)") == "starboy"
    assert strip_benign_edition("Starboy feat. Daft Punk") == "starboy"
    assert "remix" in strip_benign_edition("Starboy (feat. Daft Punk - Remix)")

    t_a = GDTrack(id="1", name="七里香 (feat. Guest)", artists=["周杰倫"], album="", pic_id="", lyric_id="", source="joox")
    t_b = GDTrack(id="2", name="七里香", artists=["周杰伦 (Jay Chou)"], album="", pic_id="", lyric_id="", source="netease")
    t_remix = GDTrack(id="3", name="七里香 (feat. Guest - Remix)", artists=["周杰倫"], album="", pic_id="", lyric_id="", source="netease")
    assert is_same_song(t_a, t_b) is True
    assert is_same_song(t_a, t_remix) is False

    t_jp1 = GDTrack(id="4", name="桜の記憶", artists=["櫻井"], album="", pic_id="", lyric_id="", source="joox")
    t_jp2 = GDTrack(id="5", name="樱的记忆"[:-3] + "の记忆", artists=["樱井"], album="", pic_id="", lyric_id="", source="netease")
    assert is_same_song(t_jp1, t_jp2) is True


def test_quota_reserve_blocks_background_while_foreground_proceeds_immediately() -> None:
    rl = RateLimiter(min_interval_sec=0.0, max_per_window=9, window_sec=60.0, burst_max=4, burst_window_sec=0.05)
    for _ in range(6):
        rl.acquire(bucket="gd")
        time.sleep(0.02)
    time.sleep(0.06)

    assert rl.has_headroom(bucket="gd", reserve_slots=3) is False
    assert rl.has_headroom(bucket="gd", reserve_slots=0) is True

    cancel = threading.Event()
    result: dict[str, object] = {}

    def _bg() -> None:
        try:
            rl.acquire(bucket="gd", reserve_slots=3, cancel_event=cancel)
            result["ok"] = True
        except DownloadCancelledError:
            result["cancelled"] = True

    th = threading.Thread(target=_bg, daemon=True)
    th.start()
    time.sleep(0.08)
    assert th.is_alive() is True
    rl.acquire(bucket="gd", reserve_slots=0)
    assert rl.get_status(bucket="gd")[0] == 7
    cancel.set()
    th.join(timeout=1.0)
    assert result.get("cancelled") is True


def test_download_audio_pause_and_range_resume_without_losing_progress(tmp_path: Path) -> None:
    payload = b"fLaC" + (b"ABCDEFGHIJKLMNOP" * 128)
    split = 1024
    pause_ev = threading.Event()
    paused_seen = threading.Event()
    pause_transitions: list[bool] = []
    seen_ranges: list[str | None] = []

    class _PausingStream(httpx.SyncByteStream):
        def __init__(self, data: bytes, pause_after_first: bool) -> None:
            self._data = data
            self._pause_after_first = pause_after_first

        def __iter__(self):
            yield self._data[:split]
            if self._pause_after_first:
                pause_ev.set()
            if len(self._data) > split:
                yield self._data[split:]

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        rng = request.headers.get("Range")
        seen_ranges.append(rng)
        if calls["n"] == 1:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(payload))},
                stream=_PausingStream(payload, pause_after_first=True),
                request=request,
            )
        assert rng == f"bytes={split}-"
        rem = payload[split:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(rem)),
                "Content-Range": f"bytes {split}-{len(payload) - 1}/{len(payload)}",
            },
            stream=_PausingStream(rem, pause_after_first=False),
            request=request,
        )

    cdn = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=cdn, cdn_client=cdn)
    dest = tmp_path / "paused_resume.flac"
    out_holder: list[Path] = []
    err_holder: list[Exception] = []

    def _on_pause(is_paused: bool) -> None:
        pause_transitions.append(is_paused)
        if is_paused:
            paused_seen.set()

    def _run() -> None:
        try:
            out_holder.append(
                client.download_audio(
                    "https://cdn.example/song.flac",
                    dest,
                    pause_event=pause_ev,
                    on_pause_change=_on_pause,
                )
            )
        except Exception as exc:
            err_holder.append(exc)

    try:
        th = threading.Thread(target=_run, daemon=True)
        th.start()
        assert paused_seen.wait(timeout=3.0)
        part = dest.with_name(dest.name + ".part")
        assert part.is_file() and part.stat().st_size == split

        pause_ev.clear()
        th.join(timeout=3.0)
        assert not err_holder
        assert out_holder == [dest]
        assert dest.read_bytes() == payload
        assert not part.exists()
        assert seen_ranges == [None, f"bytes={split}-"]
        assert pause_transitions == [True, False]
    finally:
        client.close()


def test_ui_progressive_probe_option_a_upgrade_direct_export_queue_pause_and_rounded_tooltip(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app()
    hdr16 = _fake_flac_header(bits=16, sr=44100)
    hdr24 = _fake_flac_header(bits=24, sr=96000)
    wav_bytes = _make_wav_bytes(frames=2205)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music-api.gdstudio.xyz" in url:
            src = str(request.url.params.get("source") or "")
            tid = str(request.url.params.get("id") or "")
            return httpx.Response(
                200,
                json={"url": f"https://cdn.example/{src}_{tid}.flac", "br": 999, "size": 50_000_000},
                request=request,
            )
        if "netease_n2" in url:
            return httpx.Response(
                206,
                content=hdr24,
                headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr24) - 1}/85000000"},
                request=request,
            )
        return httpx.Response(
            206,
            content=hdr16,
            headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr16) - 1}/28000000"},
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl_ui.json")
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        gd_probe_mode="smart",
        gd_audio_br=999,
        strict_24bit_only=False,
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    pipe = MusicPipeline(settings=settings, gd_client=client)
    win = MainWindow(
        settings=settings,
        pipeline=pipe,
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    try:
        win.resize(1280, 820)
        win.show()
        app.processEvents()

        # Verify source_combo stays enabled across track / album / playlist modes in Online Search!
        win.set_mode("gd")
        for sub_mode in ("track", "album", "playlist"):
            win.search_mode_bar.set_mode(sub_mode)
            app.processEvents()
            assert win.source_combo.isEnabled() is True
        win.search_mode_bar.set_mode("track")
        app.processEvents()

        # 1. Option A progressive Layer-1 probe: stable table order + live quality column fill + auto-upgrade without stopping playback
        t_jx = GDTrack(
            id="j1",
            name="群青",
            artists=["YOASOBI"],
            album="THE BOOK",
            pic_id="",
            lyric_id="j1",
            source="joox",
            audio_url="https://cdn.example/joox_j1.flac",
            quality=AudioQualityInfo(
                is_flac=True,
                bits_per_sample=16,
                sample_rate_hz=44100,
                total_bytes=28_000_000,
                duration_sec=180.0,
                reported_br=999,
                extension=".flac",
            ),
        )
        t_ne = GDTrack(id="n2", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="n2", source="netease")
        t_other = GDTrack(id="o3", name="夜に駆ける", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="o3", source="netease")
        win.populate_candidates([t_jx, t_ne, t_other])

        stop_calls: list[int] = []
        monkeypatch.setattr(win.audio_player, "stop", lambda: stop_calls.append(1))
        win.audio_player._state = "playing"
        win._playing_source = t_jx.audio_url
        win._preview_source = t_jx.audio_url

        initial_bundle = TrackBundle(selected_track=t_jx, probed_counterparts=[t_jx])
        win._on_bundle_ready_for_mode(initial_bundle, "gd", anchor_track=t_jx)

        deadline = time.monotonic() + 4.0
        while (
            win._current_bundle is not None
            and win._current_bundle.selected_track.id != "n2"
            and time.monotonic() < deadline
        ):
            app.processEvents()
            time.sleep(0.02)

        assert [(c.source, c.id) for c in win._candidates] == [("joox", "j1"), ("netease", "n2"), ("netease", "o3")]
        assert win.candidate_table.item(1, 3).text() == "24-bit FLAC"
        assert win.candidate_table.item(2, 3).text() == "—"
        assert win._current_bundle is not None
        assert win._current_bundle.selected_track.id == "n2"
        assert audio_quality_rank(win._current_bundle.selected_track) > audio_quality_rank(t_jx)
        assert stop_calls == []
        win.audio_player._state = "stopped"
        win._playing_source = ""

        # 2. Direct click "下載輸出" auto-adds to Download Queue AND supports pause/resume
        assert win.export_btn.text() == "下載輸出"
        dl_started = threading.Event()
        dl_paused_observed = threading.Event()
        dl_resumed_observed = threading.Event()

        def fake_download_audio(
            url: str,
            dest_path: Path,
            progress_cb=None,
            cancel_event=None,
            *,
            pause_event=None,
            on_pause_change=None,
            **_kw,
        ) -> Path:
            dl_started.set()
            if progress_cb:
                progress_cb(len(wav_bytes) // 2, len(wav_bytes))
            wait_end = time.monotonic() + 2.0
            while pause_event is not None and not pause_event.is_set() and time.monotonic() < wait_end:
                time.sleep(0.01)
            if pause_event is not None and pause_event.is_set():
                if on_pause_change:
                    on_pause_change(True)
                dl_paused_observed.set()
                while pause_event.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("已取消")
                    time.sleep(0.01)
                if on_pause_change:
                    on_pause_change(False)
                dl_resumed_observed.set()
            dest_path.write_bytes(wav_bytes)
            if progress_cb:
                progress_cb(len(wav_bytes), len(wav_bytes))
            return dest_path

        monkeypatch.setattr(win.pipeline.gd_client, "download_audio", fake_download_audio)
        wav_track = GDTrack(
            id="n2",
            name="群青",
            artists=["YOASOBI"],
            album="THE BOOK",
            pic_id="",
            lyric_id="n2",
            source="netease",
            audio_url="https://cdn.example/netease_n2.wav",
            quality=AudioQualityInfo(is_flac=False, extension=".wav", duration_sec=1.0, total_bytes=len(wav_bytes)),
        )
        win._current_bundle.selected_track = wav_track
        win.title_edit.setText("群青")
        win.artist_edit.setText("YOASOBI")
        win.album_edit.setText("THE BOOK")

        assert len(win._gd_queue) == 0
        win._trigger_export()
        app.processEvents()
        assert len(win._gd_queue) == 1
        assert win.queue_table.rowCount() == 1
        assert win.footer_pause_btn.isVisibleTo(win) is True
        assert dl_started.wait(timeout=2.0)

        win.footer_pause_btn.click()
        app.processEvents()
        assert dl_paused_observed.wait(timeout=2.0)
        app.processEvents()
        assert win._workers.is_active_paused() is True
        assert _queue_item_state(win._gd_queue[0]) == "paused"
        assert win.footer_pause_btn.toolTip() == "繼續下載"

        win.footer_pause_btn.click()
        app.processEvents()
        assert dl_resumed_observed.wait(timeout=2.0)

        deadline = time.monotonic() + 4.0
        while win._workers.is_foreground_busy() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        assert win._gd_queue[0].status == "已完成"
        assert win._gd_queue[0].output_path == tmp_path / "out" / "群青.wav"
        assert win._gd_queue[0].output_path.is_file()
        assert not win.footer_pause_btn.isVisibleTo(win)

        # 3. Queue download pause button toggles cleanly between 暫停下載 and 繼續下載
        q_started = threading.Event()
        q_release = threading.Event()

        def _slow_queue(items, *, pause_event=None, cancel_event=None, **_kw):
            q_started.set()
            q_release.wait(timeout=2.0)
            return (1, 0)

        win._gd_queue[0].status = "待下載"
        win._refresh_queue_table()
        win.set_mode("queue")
        app.processEvents()
        win._launch_worker(
            _slow_queue,
            win._gd_queue,
            on_success=lambda _r: None,
            status_text="佇列下載中...",
            use_worker_callbacks=True,
            use_pause_callback=True,
            is_queue_job=True,
            job_kind="queue",
        )
        assert q_started.wait(timeout=2.0)
        assert win.queue_pause_btn.isVisibleTo(win) is True
        assert win.queue_pause_btn.text() == "暫停下載"
        win.queue_pause_btn.click()
        app.processEvents()
        assert win._workers.is_queue_paused() is True
        assert win.queue_pause_btn.text() == "繼續下載"
        win.queue_pause_btn.click()
        app.processEvents()
        assert win._workers.is_queue_paused() is False
        assert win.queue_pause_btn.text() == "暫停下載"
        q_release.set()
        deadline = time.monotonic() + 2.0
        while win._workers.is_active_queue_job and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()
        assert not win.queue_pause_btn.isVisibleTo(win)

        # 4. Global rounded tooltip: translucent corners + consistent border across dark/light & dialogs
        for mode_val, preset_val in (("dark", "nord"), ("light", "default")):
            win.apply_theme_settings(theme_mode=mode_val, theme_preset=preset_val)
            app.processEvents()
            pal = resolve_theme_palette(
                is_dark=(mode_val == "dark"),
                preset=preset_val,
                accent_hex=win._current_accent,
            )
            qss = build_app_qss(is_dark=(mode_val == "dark"), preset=preset_val, accent_hex="#FFAAFF")
            assert "QToolTip, QFrame#ToastBanner" not in qss
            assert f"border: 1px solid {pal.border};" in qss

            QToolTip.showText(QPoint(20, 20), "圓角懸浮提示驗證", win)
            tip_lbl = next(
                (
                    tl
                    for tl in app.topLevelWidgets()
                    if isinstance(tl, QLabel) and tl.objectName() == "qtooltip_label"
                ),
                None,
            )
            assert tip_lbl is not None
            assert tip_lbl.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
            assert bool(tip_lbl.windowFlags() & Qt.WindowType.NoDropShadowWindowHint) is True

            img = QImage(tip_lbl.size(), QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.GlobalColor.transparent)
            tip_lbl.render(img)
            w_tip, h_tip = img.width(), img.height()
            for cx, cy in ((0, 0), (w_tip - 1, 0), (0, h_tip - 1), (w_tip - 1, h_tip - 1)):
                assert img.pixelColor(cx, cy).alpha() == 0, f"square corner artifact at ({cx},{cy})"
            top_border = img.pixelColor(w_tip // 2, 0)
            exp_border = QColor(pal.border)
            assert (top_border.red(), top_border.green(), top_border.blue()) == (
                exp_border.red(),
                exp_border.green(),
                exp_border.blue(),
            )

        dlg = SettingsDialog(win.settings, parent=win)
        try:
            dlg.show()
            app.processEvents()
            QToolTip.showText(QPoint(30, 30), "設定頁懸浮提示", dlg)
            tip_lbl = next(
                (
                    tl
                    for tl in app.topLevelWidgets()
                    if isinstance(tl, QLabel) and tl.objectName() == "qtooltip_label"
                ),
                None,
            )
            assert tip_lbl is not None
            assert tip_lbl.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
            assert f"border: 1px solid {win._palette.border};" in tip_lbl.styleSheet()
        finally:
            dlg.close()
    finally:
        win._quit_completely()


def test_24bit_lock_toggle_reprobes_16bit_without_wiping_edits_and_foreground_preempts_probe(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app()
    hdr24 = _fake_flac_header(bits=24, sr=96000)
    probe_started = threading.Event()
    probe_release = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music-api.gdstudio.xyz" in url:
            src = str(request.url.params.get("source") or "")
            tid = str(request.url.params.get("id") or "")
            return httpx.Response(
                200,
                json={"url": f"https://cdn.example/{src}_{tid}.flac", "br": 999, "size": 75_000_000},
                request=request,
            )
        return httpx.Response(
            206,
            content=hdr24,
            headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr24) - 1}/75000000"},
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl_24.json")
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        gd_probe_mode="smart",
        gd_audio_br=999,
        strict_24bit_only=False,
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    pipe = MusicPipeline(settings=settings, gd_client=client)
    win = MainWindow(
        settings=settings,
        pipeline=pipe,
        settings_path=tmp_path / "settings.json",
        tasks_path=tmp_path / "tasks.json",
    )
    try:
        win.show()
        app.processEvents()

        t_jx16 = GDTrack(
            id="j1",
            name="群青",
            artists=["YOASOBI"],
            album="THE BOOK",
            pic_id="",
            lyric_id="j1",
            source="joox",
            audio_url="https://cdn.example/joox_j1.flac",
            quality=AudioQualityInfo(
                is_flac=True,
                bits_per_sample=16,
                sample_rate_hz=44100,
                total_bytes=28_000_000,
                duration_sec=180.0,
                reported_br=999,
                extension=".flac",
            ),
        )
        t_ne24 = GDTrack(id="n2", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="n2", source="netease")
        win.set_mode("gd")
        win.populate_candidates([t_jx16, t_ne24])
        win.apply_bundle_to_ui(TrackBundle(selected_track=t_jx16, probed_counterparts=[t_jx16]))
        win.title_edit.setText("使用者自訂歌名")

        win._toggle_24bit_guard()
        assert win.settings.effective_strict_24bit is True
        deadline = time.monotonic() + 3.0
        while (
            win._current_bundle is not None
            and win._current_bundle.selected_track.id != "n2"
            and time.monotonic() < deadline
        ):
            app.processEvents()
            time.sleep(0.02)

        assert win._current_bundle is not None
        assert win._current_bundle.selected_track.id == "n2"
        assert win._current_bundle.selected_track.quality is not None
        assert win._current_bundle.selected_track.quality.is_24bit_lossless is True
        assert win.title_edit.text() == "使用者自訂歌名"

        def _slow_probe(_bundle, _cands, *, item_cb=None, cancel_event=None, **_kw):
            probe_started.set()
            while cancel_event is not None and not cancel_event.is_set() and not probe_release.is_set():
                time.sleep(0.01)
            return [], False

        monkeypatch.setattr(win.pipeline, "probe_same_song_progressive", _slow_probe)
        win._probing_track_keys.add((999, "netease", "n2"))
        win._workers.launch_background_probe(_slow_probe, win._current_bundle, win._candidates)
        assert probe_started.wait(timeout=2.0)
        assert win._workers.is_background_probe_running() is True

        fg_done = threading.Event()
        win._launch_worker(
            lambda: "ok",
            on_success=lambda _r: fg_done.set(),
            status_text="前景作業中...",
        )
        assert win._probing_track_keys == set()
        assert win._workers.probe_worker is None
        deadline = time.monotonic() + 2.0
        while not fg_done.is_set() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert fg_done.is_set() is True
    finally:
        probe_release.set()
        win._quit_completely()


def test_long_pause_multiple_url_expirations_range_resume_and_gd_outage_handling(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _d, _c=None: None))
    wav_bytes = _make_wav_bytes(frames=6000)
    cut1 = len(wav_bytes) // 3
    cut2 = (len(wav_bytes) * 2) // 3

    pause_ev = threading.Event()
    paused_at: list[int] = []
    paused_sig = threading.Event()
    vkey_seq = ["v1"]
    seen_cdn_reqs: list[tuple[str, str | None]] = []

    class _ChunkPauseStream(httpx.SyncByteStream):
        def __init__(self, chunk: bytes, trigger_pause: bool) -> None:
            self._chunk = chunk
            self._trigger = trigger_pause

        def __iter__(self):
            yield self._chunk
            if self._trigger:
                pause_ev.set()
                yield b""

    def api_handler(request: httpx.Request) -> httpx.Response:
        nxt = f"v{len(vkey_seq) + 1}"
        vkey_seq.append(nxt)
        return httpx.Response(
            200,
            json={"url": f"https://cdn.example/track.wav?vkey={nxt}", "br": 999, "size": len(wav_bytes)},
            request=request,
        )

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        rng = request.headers.get("Range")
        if rng == "bytes=0-127":
            return httpx.Response(
                206,
                content=wav_bytes[:128],
                headers={
                    "Content-Type": "audio/wav",
                    "Content-Range": f"bytes 0-127/{len(wav_bytes)}",
                },
                request=request,
            )
        seen_cdn_reqs.append((url, rng))
        if "vkey=v1" in url:
            if rng is None:
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(len(wav_bytes))},
                    stream=_ChunkPauseStream(wav_bytes[:cut1], trigger_pause=True),
                    request=request,
                )
            return httpx.Response(403, request=request)
        if "vkey=v2" in url:
            if rng == f"bytes={cut1}-":
                return httpx.Response(
                    206,
                    headers={
                        "Content-Length": str(cut2 - cut1),
                        "Content-Range": f"bytes {cut1}-{len(wav_bytes) - 1}/{len(wav_bytes)}",
                    },
                    stream=_ChunkPauseStream(wav_bytes[cut1:cut2], trigger_pause=True),
                    request=request,
                )
            return httpx.Response(401, request=request)
        assert rng == f"bytes={cut2}-"
        rem = wav_bytes[cut2:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(rem)),
                "Content-Range": f"bytes {cut2}-{len(wav_bytes) - 1}/{len(wav_bytes)}",
            },
            stream=_ChunkPauseStream(rem, trigger_pause=False),
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(api_handler))
    cdn = httpx.Client(transport=httpx.MockTransport(cdn_handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=cdn, rate_limit_state_path=tmp_path / "rl_exp.json")
    pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out"), gd_audio_br=999), gd_client=client)
    track = GDTrack(
        id="t_exp",
        name="LongPauseSong",
        artists=["Artist"],
        album="Alb",
        pic_id="",
        lyric_id="",
        source="netease",
        audio_url="https://cdn.example/track.wav?vkey=v1",
        quality=AudioQualityInfo(is_flac=False, extension=".wav", total_bytes=len(wav_bytes), duration_sec=1.0),
    )
    bundle = TrackBundle(selected_track=track)
    out_holder: list[Path] = []
    err_holder: list[Exception] = []

    def _on_pause(is_paused: bool) -> None:
        if is_paused:
            paused_at.append(len(paused_at) + 1)
            paused_sig.set()

    def _run_export() -> None:
        try:
            out_holder.append(
                pipe.export_bundle(
                    bundle,
                    title="LongPauseSong",
                    artist="Artist",
                    album="Alb",
                    lyrics="",
                    cover=None,
                    pause_event=pause_ev,
                    on_pause_change=_on_pause,
                )
            )
        except Exception as exc:
            err_holder.append(exc)

    try:
        th = threading.Thread(target=_run_export, daemon=True)
        th.start()
        assert paused_sig.wait(timeout=3.0)
        paused_sig.clear()
        pause_ev.clear()
        assert paused_sig.wait(timeout=3.0)
        pause_ev.clear()
        th.join(timeout=4.0)

        assert not err_holder
        assert len(out_holder) == 1 and out_holder[0].is_file()
        assert bundle.selected_track.audio_url.endswith("vkey=v3")
        assert seen_cdn_reqs == [
            ("https://cdn.example/track.wav?vkey=v1", None),
            ("https://cdn.example/track.wav?vkey=v1", f"bytes={cut1}-"),
            ("https://cdn.example/track.wav?vkey=v2", f"bytes={cut1}-"),
            ("https://cdn.example/track.wav?vkey=v2", f"bytes={cut2}-"),
            ("https://cdn.example/track.wav?vkey=v3", f"bytes={cut2}-"),
        ]
        assert [p for p in (tmp_path / "out").glob("*.part")] == []
    finally:
        client.close()

    def api_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="<html>503</html>", request=request)

    def cdn_expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, request=request)

    api2 = httpx.Client(transport=httpx.MockTransport(api_down))
    cdn2 = httpx.Client(transport=httpx.MockTransport(cdn_expired))
    out2 = tmp_path / "out_down"
    client2 = GDClient(min_interval_sec=0.0, api_client=api2, cdn_client=cdn2, rate_limit_state_path=tmp_path / "rl_down.json")
    pipe2 = MusicPipeline(settings=AppSettings(output_dir=str(out2), gd_audio_br=999), gd_client=client2)
    try:
        stale_bundle = TrackBundle(selected_track=track)
        with pytest.raises(GDServiceUnavailableError, match="下載連結已過期"):
            pipe2.export_bundle(
                stale_bundle,
                title="LongPauseSong",
                artist="Artist",
                album="Alb",
                lyrics="",
                cover=None,
            )
        assert client2.get_service_health()[0] == "offline"
        assert [p for p in out2.glob("*.part")] == []
        assert [p for p in out2.glob(".mtb_dl_*")] == []
    finally:
        client2.close()


def test_japanese_ranking_interleaving_dj_penalty_and_cross_script_album_bridge(tmp_path: Path) -> None:
    def _t(tid: str, name: str, artists: list[str], album: str, source: str) -> GDTrack:
        return GDTrack(id=tid, name=name, artists=artists, album=album, pic_id="", lyric_id=tid, source=source)

    ne_orig = _t("461011", "恋愛サーキュレーション", ["花澤香菜"], "化物語音楽全集", "netease")
    jx_cover = _t("jx1", "戀愛サーキュレーション", ["Anime Project"], "ANISON BOX", "joox")
    jx_dj = _t("jx2", "戀愛サーキュレーション", ["DJ星澤"], "熱門精選", "joox")

    s_orig, p_orig = score_gd_candidate("恋愛サーキュレーション", ne_orig)
    s_cov, p_cov = score_gd_candidate("恋愛サーキュレーション", jx_cover)
    s_dj, p_dj = score_gd_candidate("恋愛サーキュレーション", jx_dj)
    assert not p_orig and not p_cov and p_dj
    assert s_orig > s_cov > s_dj

    _, p_dj_explicit = score_gd_candidate("DJ星澤 恋愛サーキュレーション", jx_dj)
    assert not p_dj_explicit
    dj_okawari = _t("ok1", "Luv Letter", ["DJ Okawari"], "Mirror", "netease")
    _, p_okawari = score_gd_candidate("Luv Letter", dj_okawari)
    assert not p_okawari

    def handler(request: httpx.Request) -> httpx.Response:
        src = str(request.url.params.get("source") or "")
        if src == "joox":
            return httpx.Response(
                200,
                json=[
                    {"id": "j0", "name": "願い〜あの頃のキミへ〜", "artist": ["MIREI", "RINZO"], "album": "願い〜あの頃のキミへ〜"},
                    {"id": "j1", "name": "願い〜あの頃のキミへ〜", "artist": ["MIREI"], "album": "Answer"},
                    {"id": "j2", "name": "願い〜あの頃のキミへ〜", "artist": ["DJ留白"], "album": "願い〜あの頃のキミへ〜"},
                ],
                request=request,
            )
        return httpx.Response(
            200,
            json=[
                {"id": "n0", "name": "願い～あの頃のキミへ～", "artist": ["當山みれい"], "album": "願い E.P."},
                {"id": "n1", "name": "願い～あの頃のキミへ～", "artist": ["當山みれい"], "album": "Answer"},
            ],
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl_jp.json")
    try:
        ranked = client.search_sources("願い～あの頃のキミへ～", sources=["joox", "netease"], count=5)
        ids = [(t.source, t.id) for t in ranked]
        assert ids[:4] == [("joox", "j0"), ("netease", "n0"), ("joox", "j1"), ("netease", "n1")]
        assert ids[-1] == ("joox", "j2")
        assert ranked[-1].is_variant_penalized is True
    finally:
        client.close()

    jx_mirei_ans = _t("j1", "願い〜あの頃のキミへ〜", ["MIREI"], "Answer", "joox")
    ne_touyama_ans = _t("n1", "願い～あの頃のキミへ～", ["當山みれい"], "Answer", "netease")
    assert is_same_song(jx_mirei_ans, ne_touyama_ans) is True

    jx_cover_self = _t("c1", "願い〜あの頃のキミへ〜", ["CoverGuy"], "願い〜あの頃のキミへ〜", "joox")
    ne_orig_self = _t("o1", "願い～あの頃のキミへ～", ["當山みれい"], "願い～あの頃のキミへ～", "netease")
    assert is_same_song(jx_cover_self, ne_orig_self) is False

    jx_comp = _t("c2", "願い〜あの頃のキミへ〜", ["CoverGuy"], "Anime Hits Vol. 1", "joox")
    ne_comp = _t("o2", "願い～あの頃のキミへ～", ["當山みれい"], "Anime Hits Vol. 1", "netease")
    assert is_same_song(jx_comp, ne_comp) is False

    ne_diff_cjk = _t("c3", "願い～あの頃のキミへ～", ["王村長"], "Answer", "netease")
    assert is_same_song(ne_diff_cjk, ne_touyama_ans) is False


def test_direct_export_cross_restart_part_range_resume_and_explicit_cancel_cleanup(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app()
    wav_bytes = _make_wav_bytes(frames=6000)
    cut = len(wav_bytes) // 2
    out_dir = tmp_path / "out"
    tasks_path = tmp_path / "tasks.json"
    settings_path = tmp_path / "settings.json"

    mid_written = threading.Event()
    pause_clicked = threading.Event()
    seen_ranges: list[str | None] = []

    class _HoldHalfStream(httpx.SyncByteStream):
        def __iter__(self):
            yield wav_bytes[:cut]
            mid_written.set()
            pause_clicked.wait(timeout=4.0)
            yield wav_bytes[cut : cut + 1]

    def api_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"url": "https://cdn.example/direct_resume.wav", "br": 999, "size": len(wav_bytes)},
            request=request,
        )

    def cdn_handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("Range")
        if rng == "bytes=0-127":
            return httpx.Response(
                206,
                content=wav_bytes[:128],
                headers={"Content-Type": "audio/wav", "Content-Range": f"bytes 0-127/{len(wav_bytes)}"},
                request=request,
            )
        seen_ranges.append(rng)
        if rng is None:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(wav_bytes))},
                stream=_HoldHalfStream(),
                request=request,
            )
        assert rng == f"bytes={cut}-"
        rem = wav_bytes[cut:]
        return httpx.Response(
            206,
            headers={
                "Content-Length": str(len(rem)),
                "Content-Range": f"bytes {cut}-{len(wav_bytes) - 1}/{len(wav_bytes)}",
            },
            content=rem,
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(api_handler))
    cdn = httpx.Client(transport=httpx.MockTransport(cdn_handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=cdn, rate_limit_state_path=tmp_path / "rl_dr.json")
    settings = AppSettings(
        output_dir=str(out_dir),
        gd_audio_br=999,
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    pipe = MusicPipeline(settings=settings, gd_client=client)
    win = MainWindow(
        settings=settings,
        pipeline=pipe,
        settings_path=settings_path,
        tasks_path=tasks_path,
    )
    task_id = ""
    try:
        win.show()
        app.processEvents()
        track = GDTrack(
            id="dr1",
            name="OriginalTitle",
            artists=["OriginalArtist"],
            album="OriginalAlbum",
            pic_id="",
            lyric_id="",
            source="netease",
            audio_url="https://cdn.example/direct_resume.wav",
            quality=AudioQualityInfo(is_flac=False, extension=".wav", total_bytes=len(wav_bytes), duration_sec=1.0),
        )
        win.apply_bundle_to_ui(TrackBundle(selected_track=track))
        win.title_edit.setText("直出續傳測試")
        win.artist_edit.setText("自訂歌手")
        win.album_edit.setText("自訂專輯")
        win.track_num_edit.setText("9")
        win.lyrics_edit.setPlainText("[00:01.00]Edited lyric")

        win._trigger_export()
        assert mid_written.wait(timeout=4.0)
        assert len(win._gd_queue) == 1
        task_id = win._gd_queue[0].task_id
        assert task_id

        # Pause mid-download via footer button and then close app completely (simulating app restart)
        win.footer_pause_btn.click()
        app.processEvents()
        pause_clicked.set()
        deadline = time.monotonic() + 2.0
        while win._gd_queue[0].status != "已暫停" and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert win._gd_queue[0].status == "已暫停"

        win._quit_completely()
        app.processEvents()
        assert win._had_lingering_workers is False
    finally:
        pause_clicked.set()
        if not win._is_closing:
            win._quit_completely()

    part_file = out_dir / f".mtb_dl_{task_id}.wav.part"
    assert part_file.is_file() and part_file.stat().st_size == cut

    # Reload persisted queue after restart: paused/interrupted task recovers as 待下載 with edited metadata intact
    reloaded = load_task_queue(path=tasks_path)
    assert len(reloaded) == 1
    item = reloaded[0]
    assert item.task_id == task_id
    assert item.status == "待下載"
    assert item.edited_title == "直出續傳測試"
    assert item.edited_artist == "自訂歌手"
    assert item.edited_album == "自訂專輯"
    assert item.edited_track_number == "9"
    assert item.edited_lyrics == "[00:01.00]Edited lyric"

    # Resume in a fresh pipeline instance -> must request HTTP Range from `cut` and embed edited tags
    monkeypatch.setattr("music_toolbox.pipeline.fetch_best_lyrics", lambda **_kw: (None, []))
    monkeypatch.setattr(client, "fetch_cover_candidates", lambda *_a, **_kw: [])
    pipe2 = MusicPipeline(settings=settings, gd_client=client)
    seen_ranges.clear()
    try:
        ok, fail = pipe2.run_gd_queue_export(reloaded)
        assert (ok, fail) == (1, 0)
        assert seen_ranges == [f"bytes={cut}-"]
        assert not part_file.exists()
        out_path = out_dir / "直出續傳測試.wav"
        assert out_path.is_file()
        meta = verify_embedded_file(out_path)
        assert meta["title"] == "直出續傳測試"
        assert meta["artist"] == "自訂歌手"
        assert meta["album"] == "自訂專輯"
        assert meta["track_number"] == "9"
        assert "[00:01.00]Edited lyric" in meta["lyrics"]

        # Explicit user cancel (preserve_part_event NOT set) MUST delete .part cleanly
        cancel_ev = threading.Event()
        cancel_written = threading.Event()

        class _CancelAfterHalf(httpx.SyncByteStream):
            def __iter__(self):
                yield wav_bytes[:cut]
                cancel_written.set()
                cancel_ev.set()
                yield wav_bytes[cut : cut + 1]

        def cdn_cancel(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Length": str(len(wav_bytes))},
                stream=_CancelAfterHalf(),
                request=request,
            )

        cdn_c = httpx.Client(transport=httpx.MockTransport(cdn_cancel))
        client_c = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=cdn_c, rate_limit_state_path=tmp_path / "rl_c.json")
        pipe_c = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out_cancel"), gd_audio_br=999), gd_client=client_c)
        try:
            with pytest.raises(DownloadCancelledError):
                pipe_c.export_bundle(
                    TrackBundle(selected_track=track),
                    title="CancelledTrack",
                    artist="Artist",
                    album="Alb",
                    lyrics="",
                    cover=None,
                    cancel_event=cancel_ev,
                    resume_key="explicit_cancel_key",
                )
            assert cancel_written.is_set()
            assert list((tmp_path / "out_cancel").glob("*.part")) == []
        finally:
            client_c.close()
    finally:
        client.close()
