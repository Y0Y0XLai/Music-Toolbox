"""Tests for batch folder scanning, matching, error isolation, and atomic batch export."""

from __future__ import annotations

import struct
import threading
from pathlib import Path

from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.models import AppSettings, AudioQualityInfo, BatchItem, CoverArt, GDTrack, LyricResult, TrackBundle
from music_toolbox.pipeline import MusicPipeline, scan_audio_folder
from music_toolbox.tagger import verify_embedded_file


def _write_minimal_flac(path: Path, sr: int = 48000, bps: int = 24) -> None:
    si = bytearray(34)
    si[0:4] = struct.pack(">HH", 4096, 4096)
    val = (sr << 44) | ((2 - 1) << 41) | ((bps - 1) << 36) | (sr * 10)
    si[10:18] = val.to_bytes(8, "big")
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(si))


def _dummy_cover() -> CoverArt:
    data = make_solid_image_bytes(400, 400, (20, 80, 160), fmt="JPEG")
    return CoverArt(data=data, mime="image/jpeg", width=400, height=400)


def test_scan_audio_folder_flat_and_recursive(tmp_path: Path) -> None:
    (tmp_path / "a.flac").write_bytes(b"1")
    (tmp_path / "b.MP3").write_bytes(b"2")
    (tmp_path / "notes.txt").write_text("ignore", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "c.m4a").write_bytes(b"3")

    flat = scan_audio_folder(tmp_path, recursive=False)
    assert [p.name for p in flat] == ["a.flac", "b.MP3"]

    rec = scan_audio_folder(tmp_path, recursive=True)
    assert [p.name for p in rec] == ["a.flac", "b.MP3", "c.m4a"]


def test_run_batch_match_and_export_isolates_failures(tmp_path: Path, monkeypatch) -> None:
    in_dir = tmp_path / "MyAlbum"
    in_dir.mkdir()
    good1 = in_dir / "YOASOBI - 群青.flac"
    good2 = in_dir / "The Weeknd - Starboy.flac"
    bad = in_dir / "obj_hash_random.flac"
    skipped = in_dir / "skip_me.flac"
    for p in (good1, good2, bad, skipped):
        _write_minimal_flac(p)

    out_dir = tmp_path / "out"
    pipe = MusicPipeline(settings=AppSettings(output_dir=str(out_dir), gd_min_interval_sec=0.0))
    try:
        cover = _dummy_cover()

        def fake_auto(local_path: Path, status_cb=None, cancel_event=None) -> TrackBundle:
            if "obj_hash" in local_path.name:
                raise ValueError("找不到足夠匹配的歌曲")
            is_gunjo = "群青" in local_path.name
            t = GDTrack(
                id="1" if is_gunjo else "2",
                name="群青" if is_gunjo else "Starboy",
                artists=["YOASOBI"] if is_gunjo else ["The Weeknd"],
                album="群青" if is_gunjo else "Starboy",
                pic_id="p",
                lyric_id="l",
                source="netease",
            )
            lyr = LyricResult(
                text=f"[00:01.000]<00:01.000>{t.name}<00:02.000>\n",
                source_label="LDDC · 酷狗（逐字原文）",
                is_verbatim=True,
                raw_source="KG",
                match_score=100.0,
                track_summary=f"{t.artist_str} - {t.name}",
                short_source="酷狗",
            )
            return TrackBundle(
                selected_track=t,
                local_audio_path=local_path,
                local_quality=AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=48000),
                cover=cover,
                lyrics=lyr,
                lyric_candidates=[lyr],
            )

        monkeypatch.setattr(pipe, "prepare_local_file_auto", fake_auto)

        items = [
            BatchItem(audio_path=good1, checked=True),
            BatchItem(audio_path=bad, checked=True),
            BatchItem(audio_path=good2, checked=True),
            BatchItem(audio_path=skipped, checked=False),
        ]

        ok_m, fail_m = pipe.run_batch_match(items)
        assert (ok_m, fail_m) == (2, 1)
        assert items[0].status == "已備妥"
        assert items[1].status.startswith("失敗")
        assert items[2].status == "已備妥"
        assert items[3].status == "待處理"

        # User edits title on item 0 and retries item 1 unchecked
        items[0].edited_title = "群青 (自訂版)"
        items[1].checked = False

        ok_e, fail_e, batch_out_root = pipe.run_batch_export(items, folder_name="MyAlbum")
        assert (ok_e, fail_e) == (2, 0)
        assert batch_out_root == out_dir / "MyAlbum"
        assert items[0].status == "已完成"
        assert items[2].status == "已完成"

        v0 = verify_embedded_file(items[0].output_path)
        assert v0["title"] == "群青 (自訂版)"
        assert v0["has_cover"] is True
        assert "<00:01.000>" in v0["lyrics"]

        # Test cancellation stops cleanly before remaining work
        cancel_ev = threading.Event()
        cancel_ev.set()
        pending = [BatchItem(audio_path=good1, checked=True)]
        ok_c, fail_c = pipe.run_batch_match(pending, cancel_event=cancel_ev)
        assert (ok_c, fail_c) == (0, 0)
        assert pending[0].status == "待處理"
    finally:
        pipe.close()


def test_rate_limiter_spacing_and_cancellation() -> None:
    import pytest
    from music_toolbox.gd_client import DownloadCancelledError, RateLimiter

    rl = RateLimiter(min_interval_sec=0.05)
    rl.acquire()
    rl.acquire()  # exercises _sleep_cancellable

    ev = threading.Event()
    ev.set()
    with pytest.raises(DownloadCancelledError):
        rl.acquire(cancel_event=ev)


def test_retry_failed_custom_query_and_gd_queue_export(tmp_path: Path, monkeypatch) -> None:
    from music_toolbox.models import GDQueueItem

    def _track(tid: str, name: str, match_score: float = 95.0) -> GDTrack:
        return GDTrack(
            id=tid,
            name=name,
            artists=["Artist"],
            album=name,
            pic_id="p",
            lyric_id="l",
            source="netease",
            match_score=match_score,
        )

    out_dir = tmp_path / "out"
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    ok_file = src_dir / "YOASOBI - 群青.flac"
    fail_file = src_dir / "unknown_track.flac"
    _write_minimal_flac(ok_file)
    _write_minimal_flac(fail_file)

    pipe = MusicPipeline(settings=AppSettings(output_dir=str(out_dir), gd_min_interval_sec=0.0))
    try:
        items = [
            BatchItem(audio_path=ok_file, checked=True, status="已備妥", bundle=TrackBundle(selected_track=_track("1", "群青"))),
            BatchItem(audio_path=fail_file, checked=True, status="失敗：找不到匹配", error="找不到匹配"),
        ]
        called_paths: list[Path] = []

        def fake_auto(p: Path, status_cb=None, cancel_event=None):
            called_paths.append(p)
            return TrackBundle(
                selected_track=_track("2", "Fixed Track"),
                local_audio_path=p,
                local_quality=AudioQualityInfo(is_flac=True, bits_per_sample=16, sample_rate_hz=44100),
                lyrics=LyricResult(text="[00:01.000]Fixed\n", source_label="LDDC", is_verbatim=True, raw_source="KG"),
            )

        monkeypatch.setattr(pipe, "prepare_local_file_auto", fake_auto)
        ok_r, fail_r = pipe.run_batch_retry_failed(items)
        assert (ok_r, fail_r) == (1, 0)
        assert called_paths == [fail_file]
        assert items[1].status == "已備妥"

        # Custom query search helper
        monkeypatch.setattr(
            pipe.gd_client,
            "search_both",
            lambda kw, **kwargs: [_track("9", "群青")],
        )
        monkeypatch.setattr(
            pipe,
            "prepare_local_bundle",
            lambda lp, tr, **kwargs: TrackBundle(selected_track=tr, local_audio_path=lp),
        )
        b_custom = pipe.prepare_local_file_with_query(fail_file, "YOASOBI - 群青")
        assert b_custom.selected_track.name == "群青"

        # GD Queue export (one succeeds, one fails cleanly without halting)
        good_t = _track("10", "Starboy")
        bad_t = _track("11", "Broken")
        q_items = [GDQueueItem(track=good_t), GDQueueItem(track=bad_t)]

        def fake_prepare_gd(track: GDTrack, candidates, status_cb=None):
            if track.id == "11":
                raise ValueError("串流失效")
            return TrackBundle(selected_track=track)

        def fake_export(bundle: TrackBundle, **kwargs) -> Path:
            dest = out_dir / f"{bundle.selected_track.name}.flac"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"fLaC")
            return dest

        monkeypatch.setattr(pipe, "prepare_gd_bundle", fake_prepare_gd)
        monkeypatch.setattr(pipe, "export_bundle", fake_export)
        ok_q, fail_q = pipe.run_gd_queue_export(q_items)
        assert (ok_q, fail_q) == (1, 1)
        assert q_items[0].status == "已完成"
        assert q_items[0].output_path == out_dir / "Starboy.flac"
        assert q_items[1].status.startswith("失敗")
    finally:
        pipe.close()
