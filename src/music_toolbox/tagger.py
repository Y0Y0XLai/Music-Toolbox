"""Atomic audio container metadata, cover art, and lyrics embedding."""

from __future__ import annotations

import base64
import os
import re
import threading
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .formatting import format_bytes

if TYPE_CHECKING:
    from mutagen import File as MutagenFile
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, TALB, TDRC, TIT2, TPE1, TPE2, TRCK, USLT
    from mutagen.mp3 import MP3
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis
    from mutagen.wave import WAVE

_MUTAGEN_LOCK = threading.Lock()
_MUTAGEN_LOADED = False


def _ensure_mutagen_loaded() -> None:
    """Import mutagen format modules lazily so GUI startup never pays tagger import latency."""
    global _MUTAGEN_LOADED
    if _MUTAGEN_LOADED:
        return
    with _MUTAGEN_LOCK:
        if _MUTAGEN_LOADED:
            return
        from mutagen import File as _MutagenFile
        from mutagen.flac import FLAC as _FLAC
        from mutagen.flac import Picture as _Picture
        from mutagen.id3 import APIC as _APIC
        from mutagen.id3 import TALB as _TALB
        from mutagen.id3 import TDRC as _TDRC
        from mutagen.id3 import TIT2 as _TIT2
        from mutagen.id3 import TPE1 as _TPE1
        from mutagen.id3 import TPE2 as _TPE2
        from mutagen.id3 import TRCK as _TRCK
        from mutagen.id3 import USLT as _USLT
        from mutagen.mp3 import MP3 as _MP3
        from mutagen.mp4 import MP4 as _MP4
        from mutagen.mp4 import MP4Cover as _MP4Cover
        from mutagen.oggopus import OggOpus as _OggOpus
        from mutagen.oggvorbis import OggVorbis as _OggVorbis
        from mutagen.wave import WAVE as _WAVE

        globals().update(
            {
                "MutagenFile": _MutagenFile,
                "FLAC": _FLAC,
                "Picture": _Picture,
                "APIC": _APIC,
                "TALB": _TALB,
                "TDRC": _TDRC,
                "TIT2": _TIT2,
                "TPE1": _TPE1,
                "TPE2": _TPE2,
                "TRCK": _TRCK,
                "USLT": _USLT,
                "MP3": _MP3,
                "MP4": _MP4,
                "MP4Cover": _MP4Cover,
                "OggOpus": _OggOpus,
                "OggVorbis": _OggVorbis,
                "WAVE": _WAVE,
            }
        )
        _MUTAGEN_LOADED = True

from .image_ops import (
    encode_qimage,
    inspect_image_header,
    load_qimage,
    scale_down_keep_aspect,
    to_rgb_qimage,
    validate_and_probe_image,
)
from .io_utils import atomic_copy_and_transform
from .models import CoverArt

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_filename(name: str) -> str:
    """Replace Windows-illegal filename characters cleanly."""
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", name).strip(" .")
    return cleaned or "untitled"


def prepare_cover_bytes(
    raw_bytes: bytes,
    mime: str | None = None,
    max_dim: int = 2048,
    max_bytes: int = 1_500_000,
    preserve_original: bool = False,
) -> tuple[bytes, str, int, int]:
    """Validate cover image via pure Qt; normalize to player-safe JPEG/PNG unless preserve_original is True."""
    hdr = inspect_image_header(raw_bytes)
    img = load_qimage(raw_bytes)
    width, height = img.width(), img.height()
    src_fmt = hdr.fmt
    if not src_fmt and mime:
        m_low = mime.lower()
        if "png" in m_low:
            src_fmt = "PNG"
        elif "jpeg" in m_low or "jpg" in m_low:
            src_fmt = "JPEG"
        elif "webp" in m_low:
            src_fmt = "WEBP"
    is_jpeg = src_fmt in ("JPEG", "JPG")
    is_png = src_fmt == "PNG"

    if preserve_original:
        if is_jpeg or is_png:
            raw_mime = "image/png" if is_png else "image/jpeg"
            return raw_bytes, raw_mime, width, height
        # Windows Explorer / Media Player / MP4 atoms cannot decode WEBP/GIF inside audio tags;
        # transcode losslessly to PNG to preserve full resolution and quality.
        png_bytes = encode_qimage(img, fmt="PNG")
        return png_bytes, "image/png", width, height

    needs_resize = max(width, height) > max_dim
    needs_convert = not (is_jpeg or is_png)
    needs_shrink = len(raw_bytes) > max_bytes
    # Baseline RGB JPEG avoids decoder failures on progressive or CMYK JPEGs in Windows/hardware players.
    needs_jpeg_compat = is_jpeg and (hdr.is_progressive or hdr.is_cmyk)

    if not needs_resize and not needs_convert and not needs_shrink and not needs_jpeg_compat:
        out_mime = "image/png" if is_png else "image/jpeg"
        return raw_bytes, out_mime, width, height

    working = scale_down_keep_aspect(img, max_dim) if needs_resize else img
    new_w, new_h = working.width(), working.height()

    if is_png and not needs_convert:
        png_bytes = encode_qimage(working, fmt="PNG")
        if len(png_bytes) <= max_bytes:
            return png_bytes, "image/png", new_w, new_h

    rgb_img = to_rgb_qimage(working)
    best_bytes = b""
    best_size = (rgb_img.width(), rgb_img.height())

    for dim_cap in (None, 1400, 1000):
        candidate = scale_down_keep_aspect(rgb_img, dim_cap) if dim_cap is not None else rgb_img
        cand_size = (candidate.width(), candidate.height())
        for quality in (92, 85, 78, 70):
            data = encode_qimage(candidate, fmt="JPEG", quality=quality)
            best_bytes = data
            best_size = cand_size
            if len(data) <= max_bytes:
                return data, "image/jpeg", best_size[0], best_size[1]

    return best_bytes, "image/jpeg", best_size[0], best_size[1]


def load_cover_from_file(path: Path) -> CoverArt:
    """Load and normalize a user-selected local image file as CoverArt."""
    raw = path.read_bytes()
    data, mime, w, h = prepare_cover_bytes(raw)
    return CoverArt(data=data, mime=mime, width=w, height=h, source_url=str(path), source_label="自訂")


def extract_embedded_cover(path: Path) -> CoverArt | None:
    """Extract the existing embedded front cover art from a local audio file, returning None if absent."""
    _ensure_mutagen_loaded()
    try:
        audio = MutagenFile(path)
    except Exception:
        return None
    if audio is None:
        return None

    raw_bytes: bytes | None = None
    if isinstance(audio, FLAC):
        pics = getattr(audio, "pictures", None) or []
        chosen = next((p for p in pics if getattr(p, "type", None) == 3), pics[0] if pics else None)
        if chosen is not None and getattr(chosen, "data", None):
            raw_bytes = bytes(chosen.data)
    elif isinstance(audio, MP4):
        covr = audio.tags.get("covr") if audio.tags else None
        if covr:
            raw_bytes = bytes(covr[0])
    elif isinstance(audio, (OggVorbis, OggOpus)):
        b64_list = audio.tags.get("metadata_block_picture") if audio.tags else None
        if b64_list:
            try:
                pic = Picture(base64.b64decode(b64_list[0]))
                if pic.data:
                    raw_bytes = bytes(pic.data)
            except Exception:
                raw_bytes = None
    elif getattr(audio, "tags", None) is not None:
        apics = [v for k, v in audio.tags.items() if str(k).startswith("APIC")]
        chosen = next((p for p in apics if getattr(p, "type", None) == 3), apics[0] if apics else None)
        if chosen is not None and getattr(chosen, "data", None):
            raw_bytes = bytes(chosen.data)

    if not raw_bytes:
        return None
    try:
        _, mime, w, h = validate_and_probe_image(raw_bytes)
        if w <= 0 or h <= 0:
            return None
        return CoverArt(
            data=raw_bytes,
            mime=mime,
            width=w,
            height=h,
            source_url=str(path),
            source_label="原檔內嵌",
        )
    except Exception:
        return None


def _set_vorbis_field(tags: Any, key: str, value: str) -> None:
    if value:
        tags[key] = [value]
    elif key in tags:
        del tags[key]


def _make_flac_picture(cover: CoverArt, preserve_original: bool = False) -> Picture:
    pic_bytes, mime, width, height = prepare_cover_bytes(
        cover.data,
        cover.mime,
        preserve_original=preserve_original,
    )
    depth = 24
    if mime == "image/png" and inspect_image_header(pic_bytes).has_alpha:
        depth = 32
    pic = Picture()
    pic.type = 3  # Front cover
    pic.mime = mime
    pic.desc = ""
    pic.width = width
    pic.height = height
    pic.depth = depth
    pic.data = pic_bytes
    return pic


def _flac_metadata_bytes(path: Path) -> int:
    """Return total FLAC header + metadata block bytes before the first audio frame."""
    with path.open("rb") as fh:
        if fh.read(4) != b"fLaC":
            return 0
        pos = 4
        while True:
            hdr = fh.read(4)
            if len(hdr) < 4:
                return pos
            is_last = bool(hdr[0] & 0x80)
            blen = int.from_bytes(hdr[1:4], "big")
            pos += 4 + blen
            if is_last:
                return pos
            fh.seek(blen, os.SEEK_CUR)


def _parse_track_tuple(raw: str) -> tuple[int, int] | None:
    m = re.match(r"^\s*(\d+)(?:\s*/\s*(\d+))?", raw or "")
    if not m:
        return None
    track = int(m.group(1))
    if track <= 0:
        return None
    total = int(m.group(2)) if m.group(2) else 0
    return (track, total)


def _apply_id3_tags(
    tags: Any,
    *,
    title: str,
    artist: str,
    album: str,
    lyrics: str,
    cover: CoverArt | None,
    track_number: str = "",
    year: str = "",
    album_artist: str = "",
    preserve_original_cover: bool = False,
) -> None:
    for frame_id in ("TIT2", "TPE1", "TALB", "TRCK", "TDRC", "TYER", "TDAT", "TPE2", "USLT", "SYLT", "APIC"):
        tags.delall(frame_id)
    # Use UTF-16 (encoding=1) for text frames and Latin-1 (encoding=0) with empty desc for APIC,
    # then downgrade to ID3v2.3 so Windows Explorer, Media Player, and hardware players render covers reliably.
    if title:
        tags.add(TIT2(encoding=1, text=[title]))
    if artist:
        tags.add(TPE1(encoding=1, text=[artist]))
    if album:
        tags.add(TALB(encoding=1, text=[album]))
    if track_number:
        tags.add(TRCK(encoding=1, text=[track_number]))
    if year:
        tags.add(TDRC(encoding=1, text=[year]))
    if album_artist:
        tags.add(TPE2(encoding=1, text=[album_artist]))
    if lyrics:
        tags.add(USLT(encoding=1, lang="eng", desc="", text=lyrics))
    if cover is not None:
        pic_bytes, mime, _, _ = prepare_cover_bytes(
            cover.data,
            cover.mime,
            preserve_original=preserve_original_cover,
        )
        tags.add(APIC(encoding=0, mime=mime, type=3, desc="", data=pic_bytes))
    tags.update_to_v23()


def _embed_into_path(
    path: Path,
    *,
    title: str,
    artist: str,
    album: str,
    lyrics: str,
    cover: CoverArt | None,
    track_number: str = "",
    year: str = "",
    album_artist: str = "",
    preserve_original_cover: bool = False,
) -> None:
    _ensure_mutagen_loaded()
    ext = path.suffix.lower()

    if ext == ".flac":
        audio = FLAC(path)
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        if "UNSYNCEDLYRICS" in audio.tags:
            del audio.tags["UNSYNCEDLYRICS"]
        _set_vorbis_field(audio.tags, "TITLE", title)
        _set_vorbis_field(audio.tags, "ARTIST", artist)
        _set_vorbis_field(audio.tags, "ALBUM", album)
        _set_vorbis_field(audio.tags, "TRACKNUMBER", track_number)
        _set_vorbis_field(audio.tags, "DATE", year)
        _set_vorbis_field(audio.tags, "ALBUMARTIST", album_artist)
        _set_vorbis_field(audio.tags, "LYRICS", lyrics)
        audio.clear_pictures()
        if cover is not None:
            audio.add_picture(_make_flac_picture(cover, preserve_original=preserve_original_cover))
        audio.save()
        return

    if ext == ".mp3":
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        _apply_id3_tags(
            audio.tags,
            title=title,
            artist=artist,
            album=album,
            lyrics=lyrics,
            cover=cover,
            track_number=track_number,
            year=year,
            album_artist=album_artist,
            preserve_original_cover=preserve_original_cover,
        )
        audio.save(v2_version=3, v1=0)
        return

    if ext in (".m4a", ".mp4", ".aac"):
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        for key, val in (
            ("\xa9nam", title),
            ("\xa9ART", artist),
            ("\xa9alb", album),
            ("\xa9day", year),
            ("aART", album_artist),
            ("\xa9lyr", lyrics),
        ):
            if val:
                audio.tags[key] = [val]
            elif key in audio.tags:
                del audio.tags[key]
        tr_tuple = _parse_track_tuple(track_number)
        if tr_tuple is not None:
            audio.tags["trkn"] = [tr_tuple]
        elif "trkn" in audio.tags:
            del audio.tags["trkn"]
        if cover is not None:
            pic_bytes, mime, _, _ = prepare_cover_bytes(
                cover.data,
                cover.mime,
                preserve_original=preserve_original_cover,
            )
            if mime not in ("image/jpeg", "image/png"):
                pic_bytes, mime, _, _ = prepare_cover_bytes(cover.data, cover.mime, preserve_original=False)
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio.tags["covr"] = [MP4Cover(pic_bytes, imageformat=fmt)]
        elif "covr" in audio.tags:
            del audio.tags["covr"]
        audio.save()
        return

    if ext == ".wav":
        audio = WAVE(path)
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        _apply_id3_tags(
            audio.tags,
            title=title,
            artist=artist,
            album=album,
            lyrics=lyrics,
            cover=cover,
            track_number=track_number,
            year=year,
            album_artist=album_artist,
            preserve_original_cover=preserve_original_cover,
        )
        audio.save(v2_version=3)
        return

    if ext in (".ogg", ".opus"):
        audio = OggOpus(path) if ext == ".opus" else OggVorbis(path)
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        for stale in ("UNSYNCEDLYRICS", "METADATA_BLOCK_PICTURE"):
            if stale in audio.tags:
                del audio.tags[stale]
        _set_vorbis_field(audio.tags, "TITLE", title)
        _set_vorbis_field(audio.tags, "ARTIST", artist)
        _set_vorbis_field(audio.tags, "ALBUM", album)
        _set_vorbis_field(audio.tags, "TRACKNUMBER", track_number)
        _set_vorbis_field(audio.tags, "DATE", year)
        _set_vorbis_field(audio.tags, "ALBUMARTIST", album_artist)
        _set_vorbis_field(audio.tags, "LYRICS", lyrics)
        if cover is not None:
            pic = _make_flac_picture(cover, preserve_original=preserve_original_cover)
            audio.tags["METADATA_BLOCK_PICTURE"] = [base64.b64encode(pic.write()).decode("ascii")]
        audio.save()
        return

    raise ValueError(f"不支援內嵌標籤的音訊格式: {ext or '未知'}")


def verify_embedded_file(path: Path) -> dict[str, Any]:
    """Re-read an embedded audio file via mutagen and summarize embedded metadata/cover/lyrics."""
    _ensure_mutagen_loaded()
    audio = MutagenFile(path)
    if audio is None:
        raise ValueError(f"無法驗證輸出音訊檔: {path.name}")

    ext = path.suffix.lower()
    tags = getattr(audio, "tags", None)
    info = getattr(audio, "info", None)

    summary: dict[str, Any] = {
        "title": "",
        "artist": "",
        "album": "",
        "track_number": "",
        "year": "",
        "album_artist": "",
        "lyrics": "",
        "has_cover": False,
        "cover_bytes": 0,
        "sample_rate_hz": getattr(info, "sample_rate", None),
        "bits_per_sample": getattr(info, "bits_per_sample", None),
        "duration_sec": round(float(getattr(info, "length", 0.0)), 2) if getattr(info, "length", None) else None,
    }

    if ext == ".flac" and isinstance(audio, FLAC):
        summary["title"] = (audio.get("TITLE") or [""])[0]
        summary["artist"] = (audio.get("ARTIST") or [""])[0]
        summary["album"] = (audio.get("ALBUM") or [""])[0]
        summary["track_number"] = (audio.get("TRACKNUMBER") or [""])[0]
        summary["year"] = (audio.get("DATE") or [""])[0]
        summary["album_artist"] = (audio.get("ALBUMARTIST") or [""])[0]
        summary["lyrics"] = (audio.get("LYRICS") or [""])[0]
        if audio.pictures:
            summary["has_cover"] = True
            summary["cover_bytes"] = len(audio.pictures[0].data)
    elif ext in (".mp3", ".wav") and tags is not None:
        summary["title"] = str(tags["TIT2"].text[0]) if "TIT2" in tags and tags["TIT2"].text else ""
        summary["artist"] = str(tags["TPE1"].text[0]) if "TPE1" in tags and tags["TPE1"].text else ""
        summary["album"] = str(tags["TALB"].text[0]) if "TALB" in tags and tags["TALB"].text else ""
        summary["track_number"] = str(tags["TRCK"].text[0]) if "TRCK" in tags and tags["TRCK"].text else ""
        year_frame = tags.get("TDRC") or tags.get("TYER")
        summary["year"] = str(year_frame.text[0]) if year_frame and year_frame.text else ""
        summary["album_artist"] = str(tags["TPE2"].text[0]) if "TPE2" in tags and tags["TPE2"].text else ""
        uslts = tags.getall("USLT") if hasattr(tags, "getall") else []
        summary["lyrics"] = str(uslts[0].text) if uslts else ""
        apics = tags.getall("APIC") if hasattr(tags, "getall") else []
        if apics:
            summary["has_cover"] = True
            summary["cover_bytes"] = len(apics[0].data)
    elif ext in (".m4a", ".mp4", ".aac") and tags is not None:
        summary["title"] = str((tags.get("\xa9nam") or [""])[0])
        summary["artist"] = str((tags.get("\xa9ART") or [""])[0])
        summary["album"] = str((tags.get("\xa9alb") or [""])[0])
        trkn = tags.get("trkn") or []
        if trkn and isinstance(trkn[0], tuple) and trkn[0]:
            summary["track_number"] = str(trkn[0][0])
        summary["year"] = str((tags.get("\xa9day") or [""])[0])
        summary["album_artist"] = str((tags.get("aART") or [""])[0])
        summary["lyrics"] = str((tags.get("\xa9lyr") or [""])[0])
        covrs = tags.get("covr") or []
        if covrs:
            summary["has_cover"] = True
            summary["cover_bytes"] = len(bytes(covrs[0]))
    elif ext in (".ogg", ".opus") and tags is not None:
        summary["title"] = str((tags.get("TITLE") or [""])[0])
        summary["artist"] = str((tags.get("ARTIST") or [""])[0])
        summary["album"] = str((tags.get("ALBUM") or [""])[0])
        summary["track_number"] = str((tags.get("TRACKNUMBER") or [""])[0])
        summary["year"] = str((tags.get("DATE") or [""])[0])
        summary["album_artist"] = str((tags.get("ALBUMARTIST") or [""])[0])
        summary["lyrics"] = str((tags.get("LYRICS") or [""])[0])
        pics = tags.get("METADATA_BLOCK_PICTURE") or []
        if pics:
            summary["has_cover"] = True
            summary["cover_bytes"] = len(base64.b64decode(pics[0]))

    return summary


def embed_all_metadata(
    src_audio_path: Path,
    dest_audio_path: Path,
    *,
    title: str,
    artist: str,
    album: str,
    lyrics: str,
    cover: CoverArt | None,
    track_number: str = "",
    year: str = "",
    album_artist: str = "",
    preserve_original_cover: bool = False,
    consume_source: bool = False,
) -> Path:
    """Atomically write title, artist, album, optional advanced tags, cover art, and lyrics into one output file."""
    if not src_audio_path.is_file():
        raise FileNotFoundError(f"找不到來源音訊檔: {src_audio_path}")

    def _transform(tmp_path: Path) -> None:
        _embed_into_path(
            tmp_path,
            title=unicodedata.normalize("NFC", title).strip(),
            artist=unicodedata.normalize("NFC", artist).strip(),
            album=unicodedata.normalize("NFC", album).strip(),
            lyrics=lyrics,
            cover=cover,
            track_number=unicodedata.normalize("NFC", track_number).strip(),
            year=unicodedata.normalize("NFC", year).strip(),
            album_artist=unicodedata.normalize("NFC", album_artist).strip(),
            preserve_original_cover=preserve_original_cover,
        )
        verify_embedded_file(tmp_path)
        if not preserve_original_cover and tmp_path.suffix.lower() == ".flac":
            meta_bytes = _flac_metadata_bytes(tmp_path)
            if meta_bytes >= 3_800_000:
                raise ValueError(
                    f"FLAC 中繼資料過大（{format_bytes(meta_bytes)}），超出播放器相容上限，已中止覆寫"
                )

    if consume_source:
        dest_audio_path.parent.mkdir(parents=True, exist_ok=True)
        _transform(src_audio_path)
        src_audio_path.replace(dest_audio_path)
        return dest_audio_path

    return atomic_copy_and_transform(src_audio_path, dest_audio_path, _transform, prefix=".mtb_tmp_")
