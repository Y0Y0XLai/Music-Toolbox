"""Tests for atomic embedding of metadata, cover art, and lyrics across audio formats."""

from __future__ import annotations

import base64
import ctypes
import os
import struct
import sys
import wave
from pathlib import Path

import pytest
from mutagen.flac import FLAC

from music_toolbox.config import load_settings, save_settings
from music_toolbox.image_ops import (
    encode_qimage,
    inspect_image_header,
    make_solid_image_bytes,
)
from music_toolbox.models import AppSettings, CoverArt
from music_toolbox.tagger import embed_all_metadata, prepare_cover_bytes, verify_embedded_file


def make_rgba_noise_png_bytes(width: int, height: int, raw_rgba: bytes) -> bytes:
    from PySide6.QtGui import QImage

    img = QImage(raw_rgba, width, height, width * 4, QImage.Format.Format_RGBA8888).copy()
    return encode_qimage(img, fmt="PNG")

_SAMPLE_PROGRESSIVE_JPEG = base64.b64decode("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wgARCAAgACADASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAT/xAAWAQEBAQAAAAAAAAAAAAAAAAAAAgb/2gAMAwEAAhADEAAAAZBeoAAA/8QAFBABAAAAAAAAAAAAAAAAAAAAQP/aAAgBAQABBQIH/8QAFBEBAAAAAAAAAAAAAAAAAAAAIP/aAAgBAwEBPwEf/8QAFBEBAAAAAAAAAAAAAAAAAAAAIP/aAAgBAgEBPwEf/8QAFBABAAAAAAAAAAAAAAAAAAAAQP/aAAgBAQAGPwIH/8QAFBABAAAAAAAAAAAAAAAAAAAAQP/aAAgBAQABPyEH/9oADAMBAAIAAwAAABDzzzz/xAAUEQEAAAAAAAAAAAAAAAAAAAAg/9oACAEDAQE/EB//xAAUEQEAAAAAAAAAAAAAAAAAAAAg/9oACAECAQE/EB//xAAUEAEAAAAAAAAAAAAAAAAAAABA/9oACAEBAAE/EAf/2Q==")
_SAMPLE_CMYK_JPEG = base64.b64decode("/9j/7gAOQWRvYmUAZAAAAAAA/9sAQwAGBAUGBQQGBgUGBwcGCAoQCgoJCQoUDg8MEBcUGBgXFBYWGh0lHxobIxwWFiAsICMmJykqKRkfLTAtKDAlKCko/8AAFAgAIAAgBEMRAE0RAFkRAEsRAP/EAB8AAAEFAQEBAQEBAAAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIBAwMCBAMFBQQEAAABfQECAwAEEQUSITFBBhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrCw8TFxsfIycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v/aAA4EQwBNAFkASwAAPwD6przivHq+qaKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKK//2Q==")
_SAMPLE_WEBP = base64.b64decode("UklGRkgAAABXRUJQVlA4IDwAAABQAwCdASogACAAPm00lkekIyIhKAgAgA2JZQDLWoAAYt/sAAD7jv9CjZRMU//6aR/xpH/GkfKmah/oAAA=")


def _make_cover(width: int, height: int, fmt: str = "JPEG") -> CoverArt:
    data = make_solid_image_bytes(width, height, (40, 120, 210), fmt=fmt)
    mime = "image/png" if fmt == "PNG" else ("image/webp" if fmt == "WEBP" else "image/jpeg")
    return CoverArt(data=data, mime=mime, width=width, height=height)


def _write_minimal_flac(path: Path, sr: int = 48000, bps: int = 24) -> None:
    si = bytearray(34)
    si[0:4] = struct.pack(">HH", 4096, 4096)
    val = (sr << 44) | ((2 - 1) << 41) | ((bps - 1) << 36) | (sr * 10)
    si[10:18] = val.to_bytes(8, "big")
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(si))


def _write_minimal_mp3(path: Path) -> None:
    frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413
    path.write_bytes(frame * 3)


def _write_minimal_wav(path: Path) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(b"\x00" * 400)


def _write_minimal_m4a(path: Path) -> None:
    def atom(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", 8 + len(payload), tag) + payload

    ftyp = atom(b"ftyp", b"M4A \x00\x00\x00\x00M4A mp42isom")
    mvhd = atom(
        b"mvhd",
        struct.pack(">4B", 0, 0, 0, 0)
        + struct.pack(">4I", 0, 0, 44100, 44100)
        + b"\x00\x01\x00\x00\x01\x00"
        + b"\x00" * 10
        + struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        + b"\x00" * 24
        + struct.pack(">I", 2),
    )
    tkhd = atom(
        b"tkhd",
        struct.pack(">4B", 0, 0, 0, 3)
        + struct.pack(">3I", 0, 0, 1)
        + b"\x00" * 4
        + struct.pack(">I", 44100)
        + b"\x00" * 8
        + struct.pack(">2H", 0, 0)
        + struct.pack(">H", 0x0100)
        + b"\x00" * 2
        + struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        + struct.pack(">2I", 0, 0),
    )
    mdhd = atom(
        b"mdhd",
        struct.pack(">4B", 0, 0, 0, 0) + struct.pack(">4I", 0, 0, 44100, 44100) + struct.pack(">2H", 0x55C4, 0),
    )
    hdlr = atom(b"hdlr", struct.pack(">4B", 0, 0, 0, 0) + b"\x00" * 4 + b"soun" + b"\x00" * 12 + b"SoundHandler\x00")
    smhd = atom(b"smhd", b"\x00" * 8)
    dref = atom(b"dref", struct.pack(">2I", 0, 1) + atom(b"url ", struct.pack(">I", 1)))
    dinf = atom(b"dinf", dref)
    dec_cfg = bytes([0x04, 13, 0x40, 0x15, 0, 0, 0]) + struct.pack(">2I", 256000, 256000)
    es_desc = bytes([0x03, 3 + len(dec_cfg), 0, 1, 0]) + dec_cfg
    esds = atom(b"esds", b"\x00\x00\x00\x00" + es_desc)
    mp4a = atom(
        b"mp4a",
        b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 8 + struct.pack(">2H", 2, 16) + b"\x00" * 4 + struct.pack(">I", 44100 << 16) + esds,
    )
    stsd = atom(b"stsd", struct.pack(">2I", 0, 1) + mp4a)
    stts = atom(b"stts", struct.pack(">2I", 0, 0))
    stsc = atom(b"stsc", struct.pack(">2I", 0, 0))
    stsz = atom(b"stsz", struct.pack(">3I", 0, 0, 0))
    stco = atom(b"stco", struct.pack(">2I", 0, 0))
    stbl = atom(b"stbl", stsd + stts + stsc + stsz + stco)
    minf = atom(b"minf", smhd + dinf + stbl)
    mdia = atom(b"mdia", mdhd + hdlr + minf)
    trak = atom(b"trak", tkhd + mdia)
    moov = atom(b"moov", mvhd + trak)
    mdat = atom(b"mdat", b"\x00" * 16)
    path.write_bytes(ftyp + moov + mdat)


def test_prepare_cover_downscales_over_2048_and_preserves_smaller() -> None:
    small = _make_cover(1000, 1000, "JPEG")
    out_small, mime_s, w_s, h_s = prepare_cover_bytes(small.data, small.mime)
    assert out_small == small.data
    assert (mime_s, w_s, h_s) == ("image/jpeg", 1000, 1000)

    large = _make_cover(3000, 2400, "JPEG")
    _, mime_l, w_l, h_l = prepare_cover_bytes(large.data, large.mime)
    assert mime_l == "image/jpeg"
    assert max(w_l, h_l) == 2048
    assert w_l == 2048 and h_l == 1638


@pytest.mark.parametrize("ext", [".flac", ".mp3", ".m4a", ".wav"])
def test_embed_all_metadata_roundtrip(tmp_path: Path, ext: str) -> None:
    src = tmp_path / f"source{ext}"
    dest = tmp_path / f"out{ext}"
    if ext == ".flac":
        _write_minimal_flac(src)
    elif ext == ".mp3":
        _write_minimal_mp3(src)
    elif ext == ".m4a":
        _write_minimal_m4a(src)
    else:
        _write_minimal_wav(src)

    cover = _make_cover(600, 600, "JPEG")
    lyrics = "[00:01.000]<00:01.000>嗚呼<00:01.800>いつもの<00:03.000>\n"

    out = embed_all_metadata(
        src,
        dest,
        title="群青",
        artist="YOASOBI",
        album="群青",
        lyrics=lyrics,
        cover=cover,
    )
    assert out == dest
    assert dest.is_file()

    # Check only single file was produced (no sidecar .lrc/.jpg)
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == [f"out{ext}", f"source{ext}"]

    summary = verify_embedded_file(dest)
    assert summary["title"] == "群青"
    assert summary["artist"] == "YOASOBI"
    assert summary["album"] == "群青"
    assert "<00:01.000>嗚呼" in summary["lyrics"]
    assert summary["has_cover"] is True
    assert summary["cover_bytes"] > 0


def test_atomic_error_leaves_original_untouched(tmp_path: Path) -> None:
    corrupt = tmp_path / "bad.flac"
    original_bytes = b"not-a-valid-flac-stream"
    corrupt.write_bytes(original_bytes)

    with pytest.raises(Exception):
        embed_all_metadata(
            corrupt,
            corrupt,
            title="X",
            artist="Y",
            album="Z",
            lyrics="L",
            cover=None,
        )

    assert corrupt.read_bytes() == original_bytes
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".mtb_tmp_")]
    assert leftovers == []


def test_prepare_cover_compresses_oversized_png_under_byte_limit() -> None:
    raw_png = make_rgba_noise_png_bytes(1200, 1200, os.urandom(1200 * 1200 * 4))
    assert len(raw_png) > 1_500_000

    out_bytes, mime, w, h = prepare_cover_bytes(raw_png, "image/png")
    assert mime == "image/jpeg"
    assert (w, h) == (1200, 1200)
    assert len(out_bytes) <= 1_500_000


def _write_playable_silent_flac(path: Path) -> None:
    def crc8(data: bytes) -> int:
        crc = 0
        for b in data:
            crc ^= b
            for _ in range(8):
                crc = ((crc << 1) ^ 0x07) & 0xFF if (crc & 0x80) else (crc << 1) & 0xFF
        return crc

    def crc16(data: bytes) -> int:
        crc = 0
        for b in data:
            crc ^= b << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x8005) & 0xFFFF if (crc & 0x8000) else (crc << 1) & 0xFFFF
        return crc

    hdr = bytearray([0xFF, 0xF8, 0xC9, 0x18, 0x00])
    hdr.append(crc8(bytes(hdr)))
    sub = b"\x00\x00\x00"
    frame_no_crc = bytes(hdr) + sub + sub
    frame = frame_no_crc + struct.pack(">H", crc16(frame_no_crc))

    si = bytearray(34)
    si[0:4] = struct.pack(">HH", 4096, 4096)
    val = (44100 << 44) | ((2 - 1) << 41) | ((16 - 1) << 36) | 4096
    si[10:18] = val.to_bytes(8, "big")
    path.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34]) + bytes(si) + frame)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Media Foundation check only on Windows")
def test_embedded_flac_with_oversized_png_remains_playable_in_windows_mf(tmp_path: Path) -> None:
    src = tmp_path / "playable.flac"
    dest = tmp_path / "embedded.flac"
    _write_playable_silent_flac(src)

    raw_png = make_rgba_noise_png_bytes(1200, 1200, os.urandom(1200 * 1200 * 4))
    cover = CoverArt(data=raw_png, mime="image/png", width=1200, height=1200)

    embed_all_metadata(
        src,
        dest,
        title="願い～あの頃のキミへ～",
        artist="當山みれい",
        album="願い E.P.",
        lyrics="[00:00.246]<00:00.246>言<00:00.500>葉<00:00.900>\n",
        cover=cover,
    )

    mfplat = ctypes.windll.mfplat
    mfreadwrite = ctypes.windll.mfreadwrite
    ctypes.windll.ole32.CoInitializeEx(None, 0)
    mfplat.MFStartup(0x00020070, 0)
    try:
        reader = ctypes.c_void_p()
        hr = mfreadwrite.MFCreateSourceReaderFromURL(str(dest), None, ctypes.byref(reader))
        if reader.value:
            vt = ctypes.cast(reader, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])(reader)
        assert hr == 0, f"MFCreateSourceReaderFromURL failed: 0x{hr & 0xFFFFFFFF:08X}"
    finally:
        mfplat.MFShutdown()


def test_preserve_original_cover_embeds_oversized_png_verbatim_and_persists_setting(tmp_path: Path) -> None:
    src = tmp_path / "playable.flac"
    dest = tmp_path / "raw_cover.flac"
    _write_playable_silent_flac(src)

    raw_png = make_rgba_noise_png_bytes(1200, 1200, os.urandom(1200 * 1200 * 4))
    assert len(raw_png) > 4_000_000

    cover = CoverArt(data=raw_png, mime="image/png", width=1200, height=1200)
    embed_all_metadata(
        src,
        dest,
        title="Raw Cover",
        artist="Tester",
        album="Album",
        lyrics="[00:00.000]test\n",
        cover=cover,
        preserve_original_cover=True,
    )

    fl = FLAC(dest)
    assert len(fl.pictures) == 1
    pic = fl.pictures[0]
    assert pic.data == raw_png
    assert pic.mime == "image/png"
    assert pic.depth == 32

    cfg_path = tmp_path / "settings.json"
    saved = AppSettings(output_dir=str(tmp_path), preserve_original_cover=True)
    save_settings(saved, path=cfg_path)
    loaded = load_settings(path=cfg_path)
    assert loaded.preserve_original_cover is True


def test_mp3_and_wav_id3v23_apic_and_cross_format_cover_compatibility(tmp_path: Path) -> None:
    from mutagen.mp3 import MP3

    # 1. Progressive JPEG and CMYK JPEG normalize to baseline RGB JPEG when preserve_original=False
    assert inspect_image_header(_SAMPLE_PROGRESSIVE_JPEG).is_progressive is True
    out_prog, mime_p, _, _ = prepare_cover_bytes(_SAMPLE_PROGRESSIVE_JPEG, "image/jpeg", preserve_original=False)
    assert mime_p == "image/jpeg"
    hdr_p = inspect_image_header(out_prog)
    assert hdr_p.fmt == "JPEG"
    assert hdr_p.is_progressive is False
    assert hdr_p.is_cmyk is False

    assert inspect_image_header(_SAMPLE_CMYK_JPEG).is_cmyk is True
    out_cmyk, mime_c, _, _ = prepare_cover_bytes(_SAMPLE_CMYK_JPEG, "image/jpeg", preserve_original=False)
    assert mime_c == "image/jpeg"
    hdr_c = inspect_image_header(out_cmyk)
    assert hdr_c.fmt == "JPEG"
    assert hdr_c.is_cmyk is False

    # 2. WEBP with preserve_original=True transcodes losslessly to PNG so Windows/Apple/MP4 containers can read it
    out_webp, mime_w, w_w, h_w = prepare_cover_bytes(_SAMPLE_WEBP, "image/webp", preserve_original=True)
    assert (mime_w, w_w, h_w) == ("image/png", 32, 32)
    assert out_webp[:8] == b"\x89PNG\r\n\x1a\n"

    # 3. MP3 and WAV write ID3v2.3 (not ID3v2.4) with APIC(encoding=0, desc="") and UTF-16 text frames
    raw_png = make_rgba_noise_png_bytes(1200, 1200, os.urandom(1200 * 1200 * 4))
    compressed_cover = CoverArt(data=raw_png, mime="image/png", width=1200, height=1200)

    mp3_src = tmp_path / "src.mp3"
    mp3_out = tmp_path / "out.mp3"
    _write_minimal_mp3(mp3_src)
    embed_all_metadata(
        mp3_src,
        mp3_out,
        title="群青",
        artist="YOASOBI",
        album="群青",
        lyrics="[00:01.000]嗚呼\n",
        cover=compressed_cover,
        track_number="1/10",
        year="2020",
        album_artist="YOASOBI",
    )
    raw_mp3 = mp3_out.read_bytes()
    assert raw_mp3[:5] == b"ID3\x03\x00"
    assert raw_mp3[-128:-125] != b"TAG"  # No legacy ID3v1 tail

    mp3_tags = MP3(mp3_out).tags
    assert mp3_tags is not None
    apics = mp3_tags.getall("APIC")
    assert len(apics) == 1
    assert apics[0].encoding == 0
    assert apics[0].desc == ""
    assert apics[0].mime == "image/jpeg"
    assert mp3_tags["TIT2"].encoding == 1
    summary_mp3 = verify_embedded_file(mp3_out)
    assert summary_mp3["title"] == "群青"
    assert summary_mp3["year"] == "2020"
    assert summary_mp3["has_cover"] is True

    wav_src = tmp_path / "src.wav"
    wav_out = tmp_path / "out.wav"
    _write_minimal_wav(wav_src)
    embed_all_metadata(
        wav_src,
        wav_out,
        title="群青",
        artist="YOASOBI",
        album="群青",
        lyrics="[00:01.000]嗚呼\n",
        cover=compressed_cover,
        year="2020",
    )
    assert b"ID3\x03\x00" in wav_out.read_bytes()
    summary_wav = verify_embedded_file(wav_out)
    assert summary_wav["title"] == "群青"
    assert summary_wav["year"] == "2020"
    assert summary_wav["has_cover"] is True

    # 4. On Windows, verify native Shell IShellItemImageFactory extracts embedded cover thumbnails from MP3/FLAC/M4A
    if sys.platform == "win32":
        import uuid
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _SIZE(ctypes.Structure):
            _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

        iid = _GUID()
        ctypes.memmove(ctypes.byref(iid), uuid.UUID("{bcc18b79-ba16-442f-80c4-8a59c30c463b}").bytes_le, 16)
        ctypes.windll.ole32.CoInitializeEx(None, 2)
        shell32 = ctypes.windll.shell32
        gdi32 = ctypes.windll.gdi32

        flac_src = tmp_path / "src.flac"
        flac_out = tmp_path / "out_webp.flac"
        _write_minimal_flac(flac_src)
        webp_cover = CoverArt(data=_SAMPLE_WEBP, mime="image/webp", width=32, height=32)
        embed_all_metadata(
            flac_src,
            flac_out,
            title="群青",
            artist="YOASOBI",
            album="群青",
            lyrics="",
            cover=webp_cover,
            preserve_original_cover=True,
        )

        m4a_src = tmp_path / "src.m4a"
        m4a_out = tmp_path / "out.m4a"
        _write_minimal_m4a(m4a_src)
        embed_all_metadata(
            m4a_src,
            m4a_out,
            title="群青",
            artist="YOASOBI",
            album="群青",
            lyrics="",
            cover=compressed_cover,
            track_number="2/10",
        )

        for target_path in (mp3_out, flac_out, m4a_out):
            ptr = ctypes.c_void_p()
            hr = shell32.SHCreateItemFromParsingName(str(target_path), None, ctypes.byref(iid), ctypes.byref(ptr))
            assert hr == 0, f"SHCreateItemFromParsingName failed for {target_path.name}: 0x{hr & 0xFFFFFFFF:08X}"
            vt = ctypes.cast(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
            get_image = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, _SIZE, ctypes.c_int, ctypes.POINTER(wintypes.HBITMAP)
            )(vt[3])
            hbmp = wintypes.HBITMAP()
            hr_img = get_image(ptr, _SIZE(256, 256), 0x08, ctypes.byref(hbmp))
            has_bmp = bool(hbmp.value)
            if hbmp.value:
                gdi32.DeleteObject(hbmp)
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])(ptr)
            assert hr_img == 0 and has_bmp, f"Windows Shell thumbnail failed for {target_path.name}: 0x{hr_img & 0xFFFFFFFF:08X}"
