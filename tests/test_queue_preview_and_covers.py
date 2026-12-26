"""Tests for queue-preserved inspector, Inspector->Queue user edits, queue .part Range retry, preview cache, and cover candidates."""

from __future__ import annotations

import os
import struct
import sys
import threading
import time
import wave
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import httpx
from PySide6.QtWidgets import QApplication

from music_toolbox.audio_player import AudioPreviewPlayer
from music_toolbox.config import load_settings, save_settings
from music_toolbox.gd_client import GDClient, RateLimiter, format_gd_error_message
from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.models import (
    AppSettings,
    AudioQualityInfo,
    CloseBehavior,
    CoverArt,
    GDQueueItem,
    GDTrack,
    LyricResult,
    TrackBundle,
)
from music_toolbox.pipeline import MusicPipeline
from music_toolbox.preview_cache import PreviewAudioCache
from music_toolbox.tagger import verify_embedded_file
from music_toolbox.task_store import load_task_queue, save_task_queue
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.settings_dialog import SettingsDialog


def _app() -> QApplication:
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def _fake_flac_header(bits: int = 24, sr: int = 96000) -> bytes:
    """Build a minimal 42-byte FLAC STREAMINFO header for mock HTTP probing."""
    b18 = (sr >> 12) & 0xFF
    b19 = (sr >> 4) & 0xFF
    b20 = ((sr & 0x0F) << 4) | ((2 - 1) << 1) | (((bits - 1) >> 4) & 0x01)
    total_samples = sr * 180
    b21 = (((bits - 1) & 0x0F) << 4) | ((total_samples >> 32) & 0x0F)
    rest = total_samples.to_bytes(5, "big")[1:]
    streaminfo = bytes([0x00, 0x00, 0x00, 0x22]) + bytes(10) + bytes([b18, b19, b20, b21]) + rest + bytes(16)
    return b"fLaC" + streaminfo


def _make_wav_bytes(frames: int = 1200) -> bytes:
    import io

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(struct.pack("<hh", 50, -50) * frames)
    return buf.getvalue()


def test_gd_dual_window_rate_limiter_15m_ttl_and_error_messages(tmp_path: Path) -> None:
    rl = RateLimiter(min_interval_sec=0.0, max_per_window=9, window_sec=60.0, burst_max=4, burst_window_sec=10.0)
    for _ in range(4):
        rl.acquire(bucket="gd")
    used, lim, cd = rl.get_status(bucket="gd")
    assert used == 4 and lim == 9
    assert 0.0 < cd <= 10.1
    assert 0.0 < rl.next_release_sec(bucket="gd") <= 10.1

    api = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[], request=req)))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl.json")
    try:
        assert client.url_cache_ttl_sec == 900.0
    finally:
        client.close()

    req = httpx.Request("GET", "https://music-api.gdstudio.xyz/api.php")
    msg503, rsn503, code503, _ = format_gd_error_message(
        httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req))
    )
    assert code503 == 503 and "繁忙" in msg503 and "繁忙" in rsn503

    msg400, rsn400, code400, host400 = format_gd_error_message(
        httpx.HTTPStatusError(
            "400",
            request=req,
            response=httpx.Response(400, json={"detail": "Value of `source` is not supported."}, request=req),
        )
    )
    assert code400 == 400 and not host400 and "未開放" in msg400 and rsn400 == "音源未開放"


def test_smart_probe_mode_15m_bundle_cache_and_settings_persistence(tmp_path: Path, monkeypatch) -> None:
    _app()
    cfg_path = tmp_path / "settings.json"
    save_settings(AppSettings(output_dir=str(tmp_path / "out"), gd_probe_mode="selected_only"), path=cfg_path)
    reloaded = load_settings(path=cfg_path)
    assert reloaded.gd_probe_mode == "selected_only"

    dlg = SettingsDialog(reloaded)
    try:
        assert dlg.gd_probe_mode_combo.currentData() == "selected_only"
        idx_all = dlg.gd_probe_mode_combo.findData("all")
        dlg.gd_probe_mode_combo.setCurrentIndex(idx_all)
        assert dlg.result_settings().gd_probe_mode == "all"
    finally:
        dlg.close()

    hdr16 = _fake_flac_header(bits=16, sr=44100)
    hdr24 = _fake_flac_header(bits=24, sr=96000)
    url_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "music-api.gdstudio.xyz" in str(request.url):
            t = request.url.params.get("types")
            src = request.url.params.get("source")
            if t == "url":
                url_calls.append(str(src))
                return httpx.Response(
                    200,
                    json={"url": f"https://cdn.example/{src}.flac", "br": 999, "size": 30_000_000},
                    request=request,
                )
            if t == "pic":
                return httpx.Response(200, json={"url": ""}, request=request)
            return httpx.Response(200, json={}, request=request)
        if "joox.flac" in str(request.url):
            return httpx.Response(
                206,
                content=hdr16,
                headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr16) - 1}/30000000"},
                request=request,
            )
        return httpx.Response(
            206,
            content=hdr24,
            headers={"Content-Type": "audio/flac", "Content-Range": f"bytes 0-{len(hdr24) - 1}/50000000"},
            request=request,
        )

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl2.json")
    t_joox = GDTrack(id="j1", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="j1", source="joox")
    t_ne = GDTrack(id="n1", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="", lyric_id="n1", source="netease")
    try:
        pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out"), gd_probe_mode="smart"), gd_client=client)
        best, probed, _ = pipe.resolve_best_version(t_joox, [t_joox, t_ne], strict_24bit=False)
        assert best.source == "joox"
        assert len(probed) == 1
        assert url_calls == ["joox"]

        best_strict, probed_strict, _ = pipe.resolve_best_version(t_joox, [t_joox, t_ne], strict_24bit=True)
        assert best_strict.source == "netease"
        assert len(probed_strict) == 2
        assert url_calls == ["joox", "netease"]

        lyr_calls: list[int] = []
        fake_lyr = LyricResult(text="[00:01.000]test\n", source_label="test", raw_source="lddc", is_verbatim=False)

        def _fake_lyrics(*_a, **_kw):
            lyr_calls.append(1)
            return fake_lyr, [fake_lyr]

        monkeypatch.setattr("music_toolbox.pipeline.fetch_best_lyrics", _fake_lyrics)
        b1 = pipe.prepare_gd_bundle(t_joox, [t_joox, t_ne])
        b2 = pipe.prepare_gd_bundle(t_joox, [t_joox, t_ne])
        assert b1.selected_track.id == b2.selected_track.id
        assert len(lyr_calls) == 1
    finally:
        client.close()


def test_preview_audio_cache_lru_5_eviction_and_export_reuse(tmp_path: Path, monkeypatch) -> None:
    cache = PreviewAudioCache(cache_dir=tmp_path / "prev_cache", max_entries=5)
    try:
        for i in range(6):
            p = cache.cache_dir / f"track_{i}.flac"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"fLaC" + bytes([i]) * 64)
            key = PreviewAudioCache.make_key("netease", str(i), 999)
            if i == 0:
                cache.set_protected_path(p)
            cache.put_existing(key, p)

        assert len(cache) == 5
        assert cache.get(PreviewAudioCache.make_key("netease", "0", 999)) is not None
        assert cache.get(PreviewAudioCache.make_key("netease", "1", 999)) is None

        cache.set_protected_path(None)
        cache.clear()
        assert len(cache) == 0
    finally:
        cache.clear(close=True)

    # export_bundle reuses pre_downloaded_path directly without mutating cached preview file or calling download_audio
    cached_wav = tmp_path / "cached.wav"
    orig_wav_bytes = _make_wav_bytes(1000)
    cached_wav.write_bytes(orig_wav_bytes)

    client = GDClient(min_interval_sec=0.0, rate_limit_state_path=tmp_path / "rl3.json")
    dl_called: list[str] = []
    monkeypatch.setattr(client, "download_audio", lambda *a, **kw: dl_called.append("dl"))
    pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out")), gd_client=client)
    try:
        tr = GDTrack(
            id="99",
            name="CachedSong",
            artists=["Artist"],
            album="Album",
            pic_id="",
            lyric_id="99",
            source="netease",
            audio_url="https://cdn.example/99.wav",
            quality=AudioQualityInfo(is_flac=False, extension=".wav", mime_type="audio/wav", duration_sec=1.0),
        )
        out = pipe.export_bundle(
            TrackBundle(selected_track=tr),
            title="CachedSong",
            artist="Artist",
            album="Album",
            lyrics="",
            cover=None,
            pre_downloaded_path=cached_wav,
        )
        assert out == tmp_path / "out" / "CachedSong.wav"
        assert out.is_file()
        assert cached_wav.read_bytes() == orig_wav_bytes  # Preview cache file stayed untouched!
        assert dl_called == []
    finally:
        client.close()


def test_audio_player_seek_coalesce_getpos_failure_and_midstream_drop(monkeypatch) -> None:
    if sys.platform != "win32":
        return
    from music_toolbox import audio_player as ap_mod

    app = _app()
    setpos_targets: list[float] = []
    poll_phase = {"step": 0}

    class _FakeMfplay:
        def MFPCreateMediaPlayer(self, _src, _auto, _opts, _cb, _hwnd, out_ptr):
            out_ptr._obj.value = 0xBEEF
            return 0

    def _fake_vcall(_ptr, slot, _restype, _argtypes, *args):
        if slot == ap_mod._SLOT_GET_STATE and args:
            args[0]._obj.value = ap_mod._MFP_STATE_STOPPED if poll_phase["step"] >= 4 else ap_mod._MFP_STATE_PLAYING
            return 0
        if slot == ap_mod._SLOT_GET_DURATION and args:
            pv = args[1]._obj
            pv.vt = ap_mod._VT_I8
            pv.hVal = int(180.0 * 1e7)
            return 0
        if slot == ap_mod._SLOT_GET_POSITION and args:
            poll_phase["step"] += 1
            if poll_phase["step"] == 2:
                return -2147467259
            pv = args[1]._obj
            pv.vt = ap_mod._VT_I8
            pv.hVal = int(40.0 * 1e7)
            return 0
        if slot == ap_mod._SLOT_SET_POSITION and args:
            setpos_targets.append(round(args[1]._obj.hVal / 1e7, 2))
            return 0
        return 0

    monkeypatch.setattr(AudioPreviewPlayer, "is_available", classmethod(lambda cls: True))
    monkeypatch.setattr(AudioPreviewPlayer, "has_audio_output_device", classmethod(lambda cls: True))
    monkeypatch.setattr(AudioPreviewPlayer, "_mfplay_lib", _FakeMfplay())
    monkeypatch.setattr(ap_mod, "_vcall", _fake_vcall)

    player = AudioPreviewPlayer(loading_timeout_sec=2.0, stall_timeout_sec=5.0)
    positions: list[float] = []
    ended: list[bool] = []
    stalled: list[float] = []
    player.position_changed.connect(lambda p, _d: positions.append(p))
    player.playback_ended.connect(lambda: ended.append(True))
    player.stream_stalled.connect(stalled.append)
    try:
        player.play("https://cdn.example/stream.flac", mute=True)
        deadline = time.monotonic() + 3.0
        while not stalled and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.02)
        assert 0.0 not in positions
        assert ended == []
        assert stalled and stalled[0] >= 39.0
    finally:
        player.close()


def test_queue_preserves_right_inspector_global_single_play_and_parallel_workers(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    pipe = MusicPipeline(
        settings=settings,
        gd_client=GDClient(min_interval_sec=0.0, rate_limit_state_path=tmp_path / "rl_win.json"),
    )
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

        stop_calls: list[int] = []
        played_targets: list[str] = []
        monkeypatch.setattr(win.audio_player, "stop", lambda: stop_calls.append(1))
        monkeypatch.setattr(win.audio_player, "stop_sync", lambda *a, **kw: stop_calls.append(2))

        def _fake_play(src: str, **_kw):
            played_targets.append(src)
            win.audio_player._state = "playing"
            win.audio_player._current_source = src

        monkeypatch.setattr(win.audio_player, "play", _fake_play)
        monkeypatch.setattr(win.preview_cache, "prefetch_async", lambda *a, **kw: None)

        win.set_mode("gd")
        win.title_edit.setText("群青")
        win._update_preview_source("https://cdn.example/gunjou.flac", 240.0, cache_key="netease:1:999")
        win._toggle_preview_play()
        assert played_targets == ["https://cdn.example/gunjou.flac"]
        win._on_preview_position_changed(45.5, 240.0)
        assert win.preview_elapsed_label.text() == "00:45.50"

        win.set_mode("queue")
        app.processEvents()
        assert win.inspector_pane.isVisible() is True
        assert win.title_edit.text() == "群青"
        assert stop_calls == []
        assert win.preview_elapsed_label.text() == "00:45.50"

        win.set_mode("gd")
        app.processEvents()
        assert stop_calls == []
        assert win.preview_elapsed_label.text() == "00:45.50"

        cached_file = tmp_path / "cached_gunjou.flac"
        cached_file.write_bytes(b"fLaC" + b"\x00" * 64)
        win.preview_cache.put_existing("netease:1:999", cached_file)
        win._preview_repeat = "one"
        win._on_preview_playback_ended()
        assert played_targets[-1] == str(cached_file)

        win.set_mode("local")
        app.processEvents()
        assert stop_calls == []
        win._update_preview_source(str(tmp_path / "local.wav"), 120.0)
        assert win.preview_play_btn.toolTip() == "播放"
        win._toggle_preview_play()
        assert played_targets[-1] == str(tmp_path / "local.wav")
        assert win._playing_source == str(tmp_path / "local.wav")

        q_started = threading.Event()
        q_release = threading.Event()
        fg_started = threading.Event()
        fg_release = threading.Event()
        done_tags: list[str] = []

        def _q_job(cancel_event=None):
            q_started.set()
            q_release.wait(timeout=2.0)
            assert cancel_event is None or not cancel_event.is_set()
            return (1, 0)

        def _fg_job(cancel_event=None):
            fg_started.set()
            fg_release.wait(timeout=2.0)
            assert cancel_event is None or not cancel_event.is_set()
            return "search_ok"

        win._gd_queue.append(
            GDQueueItem(track=GDTrack(id="q1", name="Q", artists=["A"], album="", pic_id="", lyric_id="", source="netease"))
        )
        win._launch_worker(
            _q_job,
            on_success=lambda _r: done_tags.append("queue"),
            status_text="佇列中",
            use_cancel_callback=True,
            is_queue_job=True,
            job_kind="queue",
        )
        assert q_started.wait(timeout=2.0)
        assert stop_calls == []

        win._launch_worker(
            _fg_job,
            on_success=lambda _r: done_tags.append("fg"),
            status_text="搜尋中",
            use_cancel_callback=True,
        )
        assert fg_started.wait(timeout=2.0)
        assert win._workers.is_active_queue_job is True
        assert win._workers.is_foreground_busy() is True

        q_release.set()
        fg_release.set()
        deadline = time.monotonic() + 3.0
        while len(done_tags) < 2 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        assert set(done_tags) == {"queue", "fg"}
    finally:
        win._quit_completely()


def test_preview_cache_close_joins_prefetch_removes_part_and_dir_and_queue_reuses_cache(
    tmp_path: Path, monkeypatch
) -> None:
    cdir = tmp_path / "clean_prev_cache"
    cache = PreviewAudioCache(cache_dir=cdir, max_entries=5)
    started = threading.Event()

    def _slow_dl(_url: str, dest: Path, cancel_event: threading.Event | None = None) -> Path:
        part = dest.with_name(dest.name + ".part")
        with part.open("wb") as fh:
            fh.write(b"partial-audio-data")
            fh.flush()
            started.set()
            while cancel_event is not None and not cancel_event.is_set():
                time.sleep(0.01)
        part.unlink(missing_ok=True)
        raise RuntimeError("cancelled")

    cache.prefetch_async("netease:77:999", "https://cdn.example/77.flac", ".flac", _slow_dl)
    assert started.wait(timeout=2.0)
    cache.clear(close=True, join_timeout=2.0)
    assert not cdir.exists()

    q_cache = PreviewAudioCache(cache_dir=tmp_path / "q_prev_cache", max_entries=5)
    try:
        cached_wav = q_cache.cache_dir / "q99.wav"
        cached_wav.parent.mkdir(parents=True, exist_ok=True)
        cached_wav.write_bytes(_make_wav_bytes(1000))
        q_cache.put_existing(PreviewAudioCache.make_key("netease", "99", 999), cached_wav)

        client = GDClient(min_interval_sec=0.0, rate_limit_state_path=tmp_path / "rl_q.json")
        dl_calls: list[str] = []
        monkeypatch.setattr(client, "download_audio", lambda *a, **kw: dl_calls.append("dl"))
        pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "out")), gd_client=client)
        try:
            tr = GDTrack(
                id="99",
                name="QueueCached",
                artists=["Artist"],
                album="Alb",
                pic_id="",
                lyric_id="99",
                source="netease",
                audio_url="https://cdn.example/99.wav",
                quality=AudioQualityInfo(is_flac=False, extension=".wav", duration_sec=1.0),
            )
            fake_bundle = TrackBundle(selected_track=tr, probed_counterparts=[tr])
            monkeypatch.setattr(pipe, "prepare_gd_bundle", lambda *a, **kw: fake_bundle)

            q_item = GDQueueItem(track=tr, candidates=[tr])
            ok, failed = pipe.run_gd_queue_export(
                [q_item],
                preview_cache_lookup=lambda t, br: q_cache.get(PreviewAudioCache.make_key(t.source, t.id, br)),
            )
            assert (ok, failed) == (1, 0)
            assert dl_calls == []
            assert q_item.output_path is not None and q_item.output_path.is_file()
        finally:
            client.close()
    finally:
        q_cache.clear(close=True)


def test_public_cover_priority_and_inspector_edits_carried_into_queue_and_part_retry(
    tmp_path: Path, monkeypatch
) -> None:
    ne_jpg = make_solid_image_bytes(400, 400, (20, 60, 200), fmt="JPEG")
    it_jpg = make_solid_image_bytes(400, 400, (200, 60, 40), fmt="JPEG")
    gd_jpg = make_solid_image_bytes(400, 400, (40, 180, 90), fmt="JPEG")
    custom_jpg = make_solid_image_bytes(400, 400, (180, 140, 20), fmt="JPEG")

    gd_pic_calls: list[str] = []

    def handler_public_ok(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music-api.gdstudio.xyz" in url:
            if request.url.params.get("types") == "pic":
                gd_pic_calls.append(url)
            return httpx.Response(200, json={"url": "https://cdn.example/gd.jpg"}, request=request)
        if "music.163.com/api/song/detail" in url:
            return httpx.Response(
                200,
                json={"songs": [{"id": 1472480890, "album": {"picUrl": "https://p1.music.126.net/ne_orig.jpg"}}]},
                request=request,
            )
        if "itunes.apple.com/search" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "trackName": "群青",
                            "artistName": "YOASOBI",
                            "collectionName": "THE BOOK",
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                        }
                    ]
                },
                request=request,
            )
        if "p1.music.126.net" in url:
            return httpx.Response(200, content=ne_jpg, headers={"Content-Type": "image/jpeg"}, request=request)
        if "mzstatic.com" in url:
            return httpx.Response(200, content=it_jpg, headers={"Content-Type": "image/jpeg"}, request=request)
        return httpx.Response(404, request=request)

    api = httpx.Client(transport=httpx.MockTransport(handler_public_ok))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=tmp_path / "rl_c1.json")
    t_ne = GDTrack(id="1472480890", name="群青", artists=["YOASOBI"], album="THE BOOK", pic_id="p1", lyric_id="1", source="netease")
    try:
        covers = client.fetch_cover_candidates(t_ne)
        assert [c.source_label for c in covers] == ["網易雲", "iTunes"]
        assert gd_pic_calls == []
    finally:
        client.close()

    def handler_public_fail(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "music-api.gdstudio.xyz" in url:
            if request.url.params.get("types") == "pic":
                gd_pic_calls.append(url)
            return httpx.Response(200, json={"url": "https://cdn.example/gd.jpg"}, request=request)
        if "cdn.example/gd.jpg" in url:
            return httpx.Response(200, content=gd_jpg, headers={"Content-Type": "image/jpeg"}, request=request)
        return httpx.Response(503, request=request)

    api2 = httpx.Client(transport=httpx.MockTransport(handler_public_fail))
    client2 = GDClient(min_interval_sec=0.0, api_client=api2, cdn_client=api2, rate_limit_state_path=tmp_path / "rl_c2.json")
    try:
        fb_covers = client2.fetch_cover_candidates(t_ne)
        assert len(fb_covers) == 1
        assert fb_covers[0].source_label == "GD · 網易雲"
        assert len(gd_pic_calls) == 1
    finally:
        client2.close()

    # UI switcher + Inspector user edits carried into Queue + tasks.json roundtrip + queue .part Range retry
    app = _app()
    settings = AppSettings(output_dir=str(tmp_path / "out"), close_behavior=CloseBehavior.EXIT, check_update_on_startup=False)
    win = MainWindow(settings=settings, settings_path=tmp_path / "s.json", tasks_path=tmp_path / "t.json")
    win.show()
    app.processEvents()
    try:
        c_ne = CoverArt(data=ne_jpg, mime="image/jpeg", width=400, height=400, source_label="網易雲")
        c_it = CoverArt(data=it_jpg, mime="image/jpeg", width=400, height=400, source_label="iTunes")
        bundle = TrackBundle(selected_track=t_ne, cover=c_ne, cover_candidates=[c_ne, c_it])
        win.set_mode("gd")
        win.populate_candidates([t_ne])
        win.apply_bundle_to_ui(bundle)
        app.processEvents()

        assert win.cover_source_badge.isVisibleTo(win)
        assert win.cover_source_badge.text() == "網易雲 1/2"
        win.cover_next_btn.click()
        assert win.cover_source_badge.text() == "iTunes 2/2"

        # Edit fields & lyrics in Inspector before clicking "加入佇列"
        win.title_edit.setText("群青 (Custom Remaster)")
        win.artist_edit.setText("YOASOBI Custom")
        win.album_edit.setText("THE BOOK Custom")
        win.track_num_edit.setText("7")
        win.year_edit.setText("2025")
        win.album_artist_edit.setText("YOASOBI")
        win.lyrics_view.set_lyrics("[00:01.000]自訂佇列歌詞\n")

        win._add_tracks_to_gd_queue([t_ne])
        qi = win._gd_queue[0]
        assert qi.selected_cover is c_it
        assert qi.edited_title == "群青 (Custom Remaster)"
        assert qi.edited_artist == "YOASOBI Custom"
        assert qi.edited_album == "THE BOOK Custom"
        assert qi.edited_track_number == "7"
        assert qi.edited_year == "2025"
        assert qi.edited_album_artist == "YOASOBI"
        assert qi.edited_lyrics == "[00:01.000]自訂佇列歌詞\n"

        # tasks.json persistence roundtrips edited_* fields cleanly
        save_task_queue([qi], path=tmp_path / "t_roundtrip.json")
        reloaded_q = load_task_queue(path=tmp_path / "t_roundtrip.json")
        assert reloaded_q[0].edited_title == "群青 (Custom Remaster)"
        assert reloaded_q[0].edited_lyrics == "[00:01.000]自訂佇列歌詞\n"

        # Queue download fail -> retains deterministic .mtb_dl_<task_id>.wav.part -> retry resumes via HTTP Range AND embeds edited_* tags!
        monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda _d, _c=None: None))
        wav_payload = _make_wav_bytes(2000)
        half = len(wav_payload) // 2
        seen_ranges: list[str | None] = []
        phase = {"fail": True}

        class _FailStream(httpx.SyncByteStream):
            def __iter__(self):
                yield wav_payload[:half]
                raise httpx.ReadError("network dropped")

        def q_handler(request: httpx.Request) -> httpx.Response:
            rng = request.headers.get("Range")
            seen_ranges.append(rng)
            if phase["fail"]:
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(len(wav_payload))},
                    stream=_FailStream(),
                    request=request,
                )
            assert rng == f"bytes={half}-"
            rem = wav_payload[half:]
            return httpx.Response(
                206,
                headers={
                    "Content-Length": str(len(rem)),
                    "Content-Range": f"bytes {half}-{len(wav_payload) - 1}/{len(wav_payload)}",
                },
                content=rem,
                request=request,
            )

        q_http = httpx.Client(transport=httpx.MockTransport(q_handler))
        q_client = GDClient(min_interval_sec=0.0, api_client=q_http, cdn_client=q_http, rate_limit_state_path=tmp_path / "rl_qr.json")
        q_pipe = MusicPipeline(settings=AppSettings(output_dir=str(tmp_path / "q_out")), gd_client=q_client)
        try:
            tr_wav = GDTrack(
                id="1472480890",
                name="群青",
                artists=["YOASOBI"],
                album="THE BOOK",
                pic_id="",
                lyric_id="1",
                source="netease",
                audio_url="https://cdn.example/q.wav",
                quality=AudioQualityInfo(is_flac=False, extension=".wav", total_bytes=len(wav_payload), duration_sec=1.0),
            )
            qi.track = tr_wav
            monkeypatch.setattr(q_pipe, "prepare_gd_bundle", lambda *_a, **_kw: TrackBundle(selected_track=tr_wav, cover=c_ne))

            # 1st attempt fails on persistent outage -> deterministic .part remains on disk!
            ok1, fail1 = q_pipe.run_gd_queue_export([qi])
            assert (ok1, fail1) == (0, 1)
            part_file = tmp_path / "q_out" / f".mtb_dl_{qi.task_id}.wav.part"
            assert part_file.is_file() and part_file.stat().st_size == half

            # 2nd attempt ("重試失敗") resumes from half via HTTP Range and embeds user's edited_* tags!
            phase["fail"] = False
            qi.status = "待下載"
            seen_ranges.clear()
            ok2, fail2 = q_pipe.run_gd_queue_export([qi])
            assert (ok2, fail2) == (1, 0)
            assert seen_ranges == [f"bytes={half}-"]
            assert not part_file.exists()
            assert qi.output_path == tmp_path / "q_out" / "群青 (Custom Remaster).wav"
            verified = verify_embedded_file(qi.output_path)
            assert verified["title"] == "群青 (Custom Remaster)"
            assert verified["artist"] == "YOASOBI Custom"
            assert verified["track_number"] == "7"
        finally:
            q_client.close()

        # Dropping a local custom image tags it as 自訂
        custom_file = tmp_path / "my_cover.jpg"
        custom_file.write_bytes(custom_jpg)
        win._apply_dropped_cover_file(custom_file)
        assert win._current_cover is not None and win._current_cover.source_label == "自訂"
        assert win.cover_source_badge.text() == "自訂 1/3"
    finally:
        win._quit_completely()


def test_status_bar_now_playing_quick_controls_and_per_page_footer_decluttering(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    settings = AppSettings(output_dir=str(tmp_path / "out"), close_behavior=CloseBehavior.EXIT, check_update_on_startup=False)
    win = MainWindow(settings=settings, settings_path=tmp_path / "s.json", tasks_path=tmp_path / "t.json")
    win.show()
    app.processEvents()
    try:
        assert win.queue_footer.isAncestorOf(win.queue_view_start_btn)
        assert win.queue_footer.isAncestorOf(win.queue_retry_failed_btn)
        assert win.mode_stack.isAncestorOf(win.queue_clear_done_btn)
        assert win.mode_stack.isAncestorOf(win.queue_clear_all_btn)
        assert not hasattr(win, "queue_clear_btn")

        win.set_mode("queue")
        app.processEvents()
        assert not win.queue_start_btn.isVisibleTo(win)
        assert not win.queue_status_label.isVisibleTo(win)

        assert not win.now_playing_wrap.isVisibleTo(win)

        def _fake_play(src: str, **_kw) -> None:
            win.audio_player._state = "playing"
            win.audio_player._current_source = src
            win._on_preview_state_changed("playing")

        def _fake_pause() -> None:
            win.audio_player._state = "paused"
            win._on_preview_state_changed("paused")

        def _fake_resume() -> None:
            win.audio_player._state = "playing"
            win._on_preview_state_changed("playing")

        def _fake_stop() -> None:
            win.audio_player._state = "stopped"
            win._on_preview_state_changed("stopped")

        monkeypatch.setattr(win.audio_player, "play", _fake_play)
        monkeypatch.setattr(win.audio_player, "pause", _fake_pause)
        monkeypatch.setattr(win.audio_player, "resume", _fake_resume)
        monkeypatch.setattr(win.audio_player, "stop", _fake_stop)

        win.set_mode("gd")
        t1 = GDTrack(
            id="1",
            name="群青",
            artists=["YOASOBI"],
            album="THE BOOK",
            pic_id="",
            lyric_id="1",
            source="netease",
            audio_url="https://cdn.example/gunjou.flac",
            quality=AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=96000, duration_sec=240.0),
        )
        win.populate_candidates([t1])
        win.apply_bundle_to_ui(TrackBundle(selected_track=t1))
        win._toggle_preview_play()
        app.processEvents()

        assert win.now_playing_wrap.isVisibleTo(win)
        assert win.now_playing_label_btn.text() == "群青 - YOASOBI"
        assert "♪" not in win.now_playing_label_btn.text()
        assert "⏸" not in win.now_playing_label_btn.text()
        assert win.now_playing_toggle_btn.objectName() == "MiniPreviewPlayBtn"
        assert not hasattr(win, "now_playing_stop_btn")
        assert win.now_playing_label_btn.x() < win.now_playing_toggle_btn.x() < win.now_playing_repeat_btn.x()

        w_before = win.now_playing_label_btn.width()
        x_toggle_before = win.now_playing_toggle_btn.x()
        win.now_playing_toggle_btn.click()
        app.processEvents()
        assert win.audio_player.state == "paused"
        assert win.now_playing_label_btn.text() == "群青 - YOASOBI"
        assert win.now_playing_label_btn.width() == w_before
        assert win.now_playing_toggle_btn.x() == x_toggle_before
        win.now_playing_toggle_btn.click()
        assert win.audio_player.state == "playing"

        assert win._preview_repeat == "off"
        win.now_playing_repeat_btn.click()
        assert win._preview_repeat == "all" and win.now_playing_repeat_btn.isChecked()
        win.now_playing_repeat_btn.click()
        assert win._preview_repeat == "one" and win.preview_repeat_btn.isChecked()
        win.now_playing_repeat_btn.click()
        assert win._preview_repeat == "off" and not win.now_playing_repeat_btn.isChecked()

        win.now_playing_label_btn.setText("Very Long Song Title That Smoothly Loops Across The Status Bar - Artist Name")
        assert win.now_playing_label_btn.is_overflowing is True
        assert win.now_playing_label_btn.width() == w_before

        win.audio_player.stop()
        assert win.audio_player.state == "stopped"
        assert not win.now_playing_wrap.isVisibleTo(win)

        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QKeySequence, QMouseEvent, QShortcut
        from music_toolbox.ui.theme import build_app_qss

        win._save_persisted_settings(search_history=["YOASOBI 群青", "米津玄師 Lemon"])
        win.search_input.setFocus()
        win._refresh_search_history_popup(win.gd_search_box, filter_text=False)
        app.processEvents()
        assert win.search_history_popup.isVisible()
        assert win.search_history_popup.width() == win.gd_search_box.width()

        outside_ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(4.0, 4.0),
            QPointF(win.status_label.mapToGlobal(win.status_label.rect().topLeft())),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(win.status_label, outside_ev)
        app.processEvents()
        assert not win.search_input.hasFocus()
        assert not win.search_history_popup.isVisible()

        assert not hasattr(win, "cmd_palette_btn")
        assert not hasattr(win, "open_command_palette")
        assert [sc for sc in win.findChildren(QShortcut) if sc.key() == QKeySequence("Ctrl+K")] == []
        qss_dark = build_app_qss(is_dark=True, accent_hex="#0A84FF")
        assert "QListWidget#LyricsPreviewList, QListWidget#SearchHistoryList { border: none;" in qss_dark

        lazy_client = GDClient(min_interval_sec=0.0, rate_limit_state_path=tmp_path / "rl_lazy.json")
        try:
            assert lazy_client._api_client is None
            assert lazy_client._cdn_client is None
            assert lazy_client.api_client is not None
        finally:
            lazy_client.close()

        stale_bundle = TrackBundle(selected_track=t1, cover=CoverArt(data=b"abc", mime="image/jpeg", width=10, height=10))
        win.pipeline._bundle_cache_set(("k1",), stale_bundle)
        win.hide()
        app.processEvents()
        sleep_stats = win._enter_tray_deep_sleep()
        assert sleep_stats["dropped_bundles"] >= 1
        assert len(win.pipeline._bundle_cache) == 0
    finally:
        win._quit_completely()


def test_queue_context_menu_splits_download_and_retry_with_unified_labels(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True)
    done_file = out_dir / "DoneTrack.flac"
    done_file.write_bytes(b"fLaC")

    settings = AppSettings(
        output_dir=str(out_dir),
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    win = MainWindow(settings=settings, settings_path=tmp_path / "s.json", tasks_path=tmp_path / "t.json")
    try:
        def _mk_item(tid: str, name: str, status: str, *, error: str = "", out: Path | None = None) -> GDQueueItem:
            tr = GDTrack(
                id=tid,
                name=name,
                artists=["Artist"],
                album="Album",
                pic_id="",
                lyric_id=tid,
                source="netease",
            )
            return GDQueueItem(track=tr, status=status, error=error, output_path=out)

        win._gd_queue = [
            _mk_item("1", "PendingTrack", "待下載"),
            _mk_item("2", "FailedTrack", "失敗：網路逾時", error="網路逾時"),
            _mk_item("3", "DoneTrack", "已完成", out=done_file),
            _mk_item("4", "ActiveTrack", "下載中..."),
        ]
        win._refresh_queue_table()
        app.processEvents()

        # 1. Pending item: 立即下載 enabled, 重試下載 disabled
        _m0, a0 = win._build_queue_context_menu(0)
        assert a0["download"].text() == "立即下載"
        assert a0["retry"].text() == "重試下載"
        assert a0["download"].isEnabled() is True
        assert a0["retry"].isEnabled() is False
        assert a0["reveal"] is None
        assert a0["copy"].text() == "複製歌手與歌名"
        assert a0["up"] is None
        assert a0["down"] is not None and a0["down"].text() == "下移一項"
        assert a0["remove"].text() == "移除項目"

        # 2. Failed item: 立即下載 disabled, 重試下載 enabled
        _m1, a1 = win._build_queue_context_menu(1)
        assert a1["download"].isEnabled() is False
        assert a1["retry"].isEnabled() is True
        assert a1["up"] is not None and a1["up"].text() == "上移一項"
        assert a1["down"] is not None and a1["down"].text() == "下移一項"

        # 3. Completed item with file on disk: 開啟檔案位置 visible, 立即下載 enabled, 重試下載 disabled
        _m2, a2 = win._build_queue_context_menu(2)
        assert a2["download"].isEnabled() is True
        assert a2["retry"].isEnabled() is False
        assert a2["reveal"] is not None and a2["reveal"].text() == "開啟檔案位置"

        # 4. Active item while queue busy: download, retry, and remove all disabled
        monkeypatch.setattr(type(win._workers), "is_queue_busy", property(lambda _self: True))
        _m3, a3 = win._build_queue_context_menu(3)
        assert a3["download"].isEnabled() is False
        assert a3["retry"].isEnabled() is False
        assert a3["remove"].isEnabled() is False

        # 5. Single-row retry resets error/progress, clears cooldowns, and targets only that row
        monkeypatch.setattr(type(win._workers), "is_queue_busy", property(lambda _self: False))
        cleared = {"count": 0}
        started: list[tuple[str, set[int] | None]] = []
        monkeypatch.setattr(
            win.pipeline.gd_client,
            "clear_retry_cooldowns",
            lambda: cleared.__setitem__("count", cleared["count"] + 1),
        )
        monkeypatch.setattr(
            win,
            "_start_queue_worker",
            lambda status_text, *, only_indices=None: started.append((status_text, only_indices)),
        )
        assert win._start_single_queue_item(1, is_retry=True) is True
        assert cleared["count"] == 1
        assert win._gd_queue[1].status == "待下載"
        assert win._gd_queue[1].error == ""
        assert started == [("正在重試：FailedTrack...", {1})]
    finally:
        win._quit_completely()


def test_idle_preview_auto_refreshes_same_source_track_on_stale_error_and_stall(
    tmp_path: Path, monkeypatch
) -> None:
    """After long idle, stale/expired preview URLs proactively or reactively refresh same-source track data and play."""
    from music_toolbox.ui.inspector_controller import PREVIEW_URL_STALE_SEC

    app = _app()
    settings = AppSettings(
        output_dir=str(tmp_path / "out"),
        close_behavior=CloseBehavior.EXIT,
        check_update_on_startup=False,
    )
    win = MainWindow(settings=settings, settings_path=tmp_path / "s.json", tasks_path=tmp_path / "t.json")
    try:
        old_url = "https://cdn.example/expired_v1.flac"
        fresh_url_1 = "https://cdn.example/fresh_v2.flac"
        fresh_url_2 = "https://cdn.example/fresh_v3.flac"
        fresh_url_3 = "https://cdn.example/fresh_v4.flac"
        q_24 = AudioQualityInfo(
            is_flac=True,
            bits_per_sample=24,
            sample_rate_hz=96000,
            duration_sec=210.0,
            extension=".flac",
        )
        orig_track = GDTrack(
            id="t100",
            name="群青",
            artists=["YOASOBI"],
            album="THE BOOK",
            pic_id="p1",
            lyric_id="t100",
            source="joox",
            audio_url=old_url,
            quality=q_24,
        )
        win.populate_candidates([orig_track])
        win.apply_bundle_to_ui(TrackBundle(selected_track=orig_track))
        # Simulate user editing metadata before idle — auto-refresh must preserve user edits
        win.title_edit.setText("群青 (自訂標題)")

        played_calls: list[tuple[str, float]] = []

        def _fake_play(src: str, **kw) -> None:
            played_calls.append((src, float(kw.get("start_pos_sec", 0.0) or 0.0)))
            win.audio_player._state = "playing"
            win.audio_player._current_source = src
            win._on_preview_state_changed("playing")

        monkeypatch.setattr(win.audio_player, "play", _fake_play)
        monkeypatch.setattr(win.preview_cache, "prefetch_async", lambda *a, **kw: None)

        refreshed_queue = [
            GDTrack(
                id="t100",
                name="群青",
                artists=["YOASOBI"],
                album="THE BOOK",
                pic_id="p1",
                lyric_id="t100",
                source="joox",
                audio_url=fresh_url_1,
                quality=q_24,
            ),
            GDTrack(
                id="t100",
                name="群青",
                artists=["YOASOBI"],
                album="THE BOOK",
                pic_id="p1",
                lyric_id="t100",
                source="joox",
                audio_url=fresh_url_2,
                quality=q_24,
            ),
            GDTrack(
                id="t100_new",
                name="群青",
                artists=["YOASOBI"],
                album="THE BOOK",
                pic_id="p2",
                lyric_id="t100_new",
                source="joox",
                audio_url=fresh_url_3,
                quality=q_24,
            ),
        ]
        refresh_sources: list[str] = []

        def _fake_refresh(track: GDTrack, *, br=None, cancel_event=None) -> GDTrack:
            refresh_sources.append(track.source)
            return refreshed_queue.pop(0)

        monkeypatch.setattr(win.pipeline, "refresh_track_audio_for_preview", _fake_refresh)

        def _wait_plays(expected: int) -> None:
            deadline = time.monotonic() + 3.0
            while len(played_calls) < expected and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)

        # 1. Proactive refresh: URL aged beyond PREVIEW_URL_STALE_SEC refreshes before playing
        win._preview_url_fetched_at[old_url] = time.monotonic() - (PREVIEW_URL_STALE_SEC + 60.0)
        win._toggle_preview_play()
        _wait_plays(1)
        assert played_calls[-1] == (fresh_url_1, 0.0)
        assert refresh_sources == ["joox"]
        assert win._preview_source == fresh_url_1
        assert win._current_bundle is not None and win._current_bundle.selected_track.audio_url == fresh_url_1
        assert win.title_edit.text() == "群青 (自訂標題)"

        # 2. Reactive refresh on mid-stream stall resumes from exact stalled position with fresh URL
        win._preview_url_refresh_retries = 0
        win._on_preview_stream_stalled(42.5)
        _wait_plays(2)
        assert played_calls[-1] == (fresh_url_2, 42.5)
        assert refresh_sources == ["joox", "joox"]
        assert win._playing_source == fresh_url_2

        # 3. Reactive refresh on playback error (e.g. HTTP 403/410) updates even rotated same-source track ID
        win._preview_url_refresh_retries = 0
        win._preview_position = 18.25
        win._on_preview_error("無法連線至音訊串流（連結可能已過期或網路中斷）")
        _wait_plays(3)
        assert played_calls[-1] == (fresh_url_3, 18.25)
        assert win._current_bundle is not None and win._current_bundle.selected_track.id == "t100_new"
        assert win._candidates[0].id == "t100_new"

        # 4. Pipeline same-source re-search fallback when old ID returns empty URL
        probed_ids: list[str] = []

        def _fake_probe(tr: GDTrack, **kw) -> GDTrack:
            probed_ids.append(tr.id)
            if tr.id == "stale_id":
                return GDTrack(
                    id=tr.id, name=tr.name, artists=tr.artists, album=tr.album,
                    pic_id=tr.pic_id, lyric_id=tr.lyric_id, source=tr.source,
                    audio_url="", quality=None,
                )
            return GDTrack(
                id=tr.id, name=tr.name, artists=tr.artists, album=tr.album,
                pic_id=tr.pic_id, lyric_id=tr.lyric_id, source=tr.source,
                audio_url="https://cdn.example/researched.flac", quality=q_24,
            )

        monkeypatch.setattr(win.pipeline.gd_client, "probe_track_audio", _fake_probe)
        monkeypatch.setattr(
            win.pipeline.gd_client,
            "search_sources",
            lambda kw, srcs, **kwargs: [
                GDTrack(
                    id="fresh_same_src_id",
                    name="群青",
                    artists=["YOASOBI"],
                    album="THE BOOK",
                    pic_id="p_new",
                    lyric_id="fresh_same_src_id",
                    source=srcs[0],
                )
            ],
        )
        # Call real pipeline method directly
        from music_toolbox.pipeline import MusicPipeline

        stale_tr = GDTrack(
            id="stale_id",
            name="群青",
            artists=["YOASOBI"],
            album="THE BOOK",
            pic_id="p1",
            lyric_id="stale_id",
            source="joox",
            audio_url=old_url,
            quality=q_24,
        )
        recovered = MusicPipeline.refresh_track_audio_for_preview(win.pipeline, stale_tr)
        assert probed_ids == ["stale_id", "fresh_same_src_id"]
        assert recovered.source == "joox"
        assert recovered.id == "fresh_same_src_id"
        assert recovered.audio_url == "https://cdn.example/researched.flac"
    finally:
        win._quit_completely()
