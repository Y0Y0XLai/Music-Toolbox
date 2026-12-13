"""Unit tests for PR 2: rate-limit backoff/persistence, hi-res cover upgrade, albums/playlists, GD JSON import, source priority, and tag-first local match."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from music_toolbox.duplicate_guard import (
    OutputDirIndex,
    build_local_search_query,
    is_valid_embedded_tag,
    track_dedupe_key,
)
from music_toolbox.gd_client import GDClient, RateLimiter
from music_toolbox.gd_import import (
    extract_netease_playlist_id,
    load_gd_export_file,
    parse_gd_export_payload,
)
from music_toolbox.matcher import select_best_audio_candidate, source_quality_priority
from music_toolbox.models import AudioQualityInfo, GDQueueItem, GDTrack


def _make_track(
    *,
    source: str,
    tid: str,
    name: str = "Starboy",
    artists: list[str] | None = None,
    bits: int = 24,
    sr: int = 48000,
    size: int = 50_000_000,
) -> GDTrack:
    return GDTrack(
        id=tid,
        name=name,
        artists=artists or ["The Weeknd"],
        album="Starboy",
        pic_id="p1",
        lyric_id=tid,
        source=source,
        audio_url=f"https://cdn.example/{source}/{tid}.flac",
        quality=AudioQualityInfo(
            is_flac=True,
            bits_per_sample=bits,
            sample_rate_hz=sr,
            channels=2,
            duration_sec=230.0,
            total_bytes=size,
            reported_br=999,
            extension=".flac",
        ),
    )


def test_source_quality_priority_tiebreaks_identical_specs() -> None:
    assert source_quality_priority("qobuz") > source_quality_priority("tidal")
    assert source_quality_priority("tidal") > source_quality_priority("joox")
    assert source_quality_priority("joox") == source_quality_priority("tencent")
    assert source_quality_priority("joox") > source_quality_priority("netease")

    ne = _make_track(source="netease", tid="ne1", bits=24, sr=48000, size=55_000_000)
    jx = _make_track(source="joox", tid="jx1", bits=24, sr=48000, size=52_000_000)
    td = _make_track(source="tidal", tid="td1", bits=24, sr=48000, size=51_000_000)
    qb = _make_track(source="qobuz", tid="qb1", bits=24, sr=48000, size=50_000_000)

    best = select_best_audio_candidate([ne, jx, td, qb], strict_24bit=True)
    assert best is not None and best.source == "qobuz"

    best_no_qb = select_best_audio_candidate([ne, jx, td], strict_24bit=True)
    assert best_no_qb is not None and best_no_qb.source == "tidal"

    ne_96 = _make_track(source="netease", tid="ne96", bits=24, sr=96000, size=90_000_000)
    best_sr = select_best_audio_candidate([qb, ne_96], strict_24bit=True)
    assert best_sr is not None and best_sr.id == "ne96"


def test_rate_limiter_observable_buckets_and_persistence(tmp_path: Path) -> None:
    state_file = tmp_path / "rate_limit.json"
    events: list[tuple[int, int, float]] = []

    rl1 = RateLimiter(min_interval_sec=0.0, max_per_window=5, window_sec=300.0, state_path=state_file)
    rl1.add_listener(lambda used, lim, cd: events.append((used, lim, cd)))
    rl1.acquire(bucket="host_a")
    rl1.acquire(bucket="host_a")
    rl1.acquire(bucket="host_b")

    used_a, lim_a, cd_a = rl1.get_status(bucket="host_a")
    used_b, lim_b, _ = rl1.get_status(bucket="host_b")
    assert (used_a, lim_a) == (2, 5)
    assert (used_b, lim_b) == (1, 5)
    assert cd_a == 0.0
    assert len(events) >= 3
    assert state_file.is_file()

    rl2 = RateLimiter(min_interval_sec=0.0, max_per_window=5, window_sec=300.0, state_path=state_file)
    assert rl2.get_status(bucket="host_a")[0] == 2
    assert rl2.get_status(bucket="host_b")[0] == 1


def test_gd_client_retries_429_retry_after_and_502_504(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(RateLimiter, "_sleep_cancellable", staticmethod(lambda dur, _ce=None: sleeps.append(dur)))

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, request=request)
        if calls["n"] == 2:
            return httpx.Response(502, request=request)
        return httpx.Response(200, json=[{"id": "42", "name": "群青", "artist": ["YOASOBI"], "album": "THE BOOK", "pic_id": "p", "source": "netease"}], request=request)

    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api)
    try:
        tracks = client.search("群青", source="netease")
        assert len(tracks) == 1
        assert tracks[0].id == "42"
        assert calls["n"] == 3
        assert len(sleeps) == 2
        assert sleeps[0] == pytest.approx(3.0, abs=0.5)
        assert sleeps[1] > 0.0
    finally:
        client.close()


def test_full_platform_original_cover_url_upgraders() -> None:
    assert GDClient._upgrade_cover_urls("qobuz", "https://static.qobuz.com/images/covers/ab/cd/123_230.jpg") == [
        "https://static.qobuz.com/images/covers/ab/cd/123_org.jpg",
        "https://static.qobuz.com/images/covers/ab/cd/123_max.jpg",
        "https://static.qobuz.com/images/covers/ab/cd/123_600.jpg",
    ]
    assert GDClient._upgrade_cover_urls("netease", "https://p1.music.126.net/abc.jpg?param=300y300") == [
        "https://p1.music.126.net/abc.jpg",
    ]
    assert GDClient._upgrade_cover_urls("joox", "https://y.gtimg.cn/music/photo_new/T002/300") == [
        "https://y.gtimg.cn/music/photo_new/T002/1000",
    ]
    assert GDClient._upgrade_cover_urls("apple", "https://is1-ssl.mzstatic.com/image/thumb/a/500x500bb.jpg") == [
        "https://is1-ssl.mzstatic.com/image/thumb/a/3000x3000bb.jpg",
        "https://is1-ssl.mzstatic.com/image/thumb/a/10000x10000bb.jpg",
    ]
    assert GDClient._upgrade_cover_urls("tidal", "https://resources.tidal.com/images/abc/640x640.jpg") == [
        "https://resources.tidal.com/images/abc/1280x1280.jpg",
    ]


def test_search_album_and_fetch_playlist_endpoints(tmp_path: Path) -> None:
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen_params.append(params)
        return httpx.Response(
            200,
            json=[
                {"id": "101", "name": "Track 1", "artist": ["YOASOBI"], "album": "THE BOOK", "pic_id": "p1"},
                {"id": "102", "name": "Track 2", "artist": ["YOASOBI"], "album": "THE BOOK", "pic_id": "p1", "source": "netease"},
            ],
            request=request,
        )

    rl_path = tmp_path / "rl_bucket.json"
    api = httpx.Client(transport=httpx.MockTransport(handler))
    client = GDClient(min_interval_sec=0.0, api_client=api, cdn_client=api, rate_limit_state_path=rl_path)
    try:
        alb = client.search_album("THE BOOK", source="netease", count=20)
        assert len(alb) == 2
        assert seen_params[0]["source"] == "netease_album"
        assert alb[0].source == "netease"

        pl = client.fetch_playlist("https://music.163.com/#/playlist?id=987654321")
        assert len(pl) == 2
        assert seen_params[1]["types"] == "playlist"
        assert seen_params[1]["source"] == "netease"
        assert seen_params[1]["id"] == "987654321"
        assert pl[0].source == "netease"

        used, limit, _cd = client.get_quota_status()
        assert used == 2 and limit == 9
    finally:
        client.close()

    # Rehydrated client must immediately report persisted API_BUCKET usage on startup
    api2 = httpx.Client(transport=httpx.MockTransport(handler))
    client2 = GDClient(min_interval_sec=0.0, api_client=api2, cdn_client=api2, rate_limit_state_path=rl_path)
    try:
        assert client2.get_quota_status()[0] == 2
    finally:
        client2.close()


def test_gd_import_parses_solara_and_playlist_json(tmp_path: Path) -> None:
    assert extract_netease_playlist_id("https://music.163.com/#/playlist?id=24381616") == "24381616"
    assert extract_netease_playlist_id("24381616") == "24381616"
    assert extract_netease_playlist_id("not-a-playlist") is None

    solara_cfg = {
        "version": 1,
        "playlists": [
            {
                "id": "pl_1",
                "name": "My Favorites",
                "tracks": [
                    {"id": "1001", "name": "群青", "artist": ["YOASOBI"], "album": "THE BOOK", "source": "netease", "pic_id": "p1"},
                    {"id": "1001", "name": "群青", "artist": ["YOASOBI"], "album": "THE BOOK", "source": "netease", "pic_id": "p1"},
                ],
            }
        ],
        "favorites": [
            {"song_id": "2002", "title": "Starboy", "artists": "The Weeknd / Daft Punk", "source": "qobuz"},
        ],
    }
    parsed = parse_gd_export_payload(solara_cfg)
    assert [(t.source, t.id, t.name) for t in parsed] == [
        ("netease", "1001", "群青"),
        ("qobuz", "2002", "Starboy"),
    ]
    assert parsed[1].artists == ["The Weeknd", "Daft Punk"]

    f = tmp_path / "gdmusic_config_2026.json"
    f.write_text(json.dumps(solara_cfg, ensure_ascii=False), encoding="utf-8")
    loaded = load_gd_export_file(f)
    assert len(loaded) == 2


def test_local_tag_first_and_variant_aware_duplicate_guard(tmp_path: Path) -> None:
    assert is_valid_embedded_tag("群青") is True
    assert is_valid_embedded_tag("Track 01") is False
    assert is_valid_embedded_tag("01") is False
    assert is_valid_embedded_tag("www.example.com") is False
    assert is_valid_embedded_tag("Unknown Artist") is False

    dummy = tmp_path / "01_random_name.flac"

    def fallback(_p: Path) -> tuple[str, str | None, str | None]:
        return ("fallback query", "FallbackArtist", "FallbackTitle")

    q, art, tit, origin = build_local_search_query(dummy, {"title": "群青", "artist": "YOASOBI"}, fallback)
    assert (q, art, tit, origin) == ("YOASOBI 群青", "YOASOBI", "群青", "tags")

    q2, art2, tit2, origin2 = build_local_search_query(dummy, {"title": "Track 01", "artist": "Unknown"}, fallback)
    assert (q2, art2, tit2, origin2) == ("fallback query", "FallbackArtist", "FallbackTitle", "filename")

    assert track_dedupe_key("群青", ["YOASOBI"]) != track_dedupe_key("群青 (Live)", ["YOASOBI"])

    out_dir = tmp_path / "music"
    out_dir.mkdir()
    (out_dir / "YOASOBI - 群青.flac").write_bytes(b"fLaC")

    t_studio = _make_track(source="netease", tid="1", name="群青", artists=["YOASOBI"])
    t_live = _make_track(source="netease", tid="2", name="群青 (Live)", artists=["YOASOBI"])
    t_queued = _make_track(source="qobuz", tid="3", name="Starboy", artists=["The Weeknd"])

    idx = OutputDirIndex()
    idx.refresh_sync(out_dir)
    dups = idx.lookup(
        [t_studio, t_live, t_queued],
        output_dir=out_dir,
        queued_items=[GDQueueItem(track=t_queued, candidates=[t_queued])],
    )
    assert dups == {
        "netease:1": "已擁有",
        "qobuz:3": "已在佇列",
    }
