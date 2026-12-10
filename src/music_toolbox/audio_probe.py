"""Audio stream/file header probing and local metadata reader."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING

from .models import AudioQualityInfo

if TYPE_CHECKING:
    import httpx

_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+|\*)")
_TRACK_NUM_PREFIX_RE = re.compile(r"^\s*\d{1,3}\s*[._-]\s+(?=\S)")

_MIME_BY_EXT = {
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".wav": "audio/wav",
    ".ape": "audio/ape",
}


def _skip_id3v2_offset(data: bytes) -> int:
    """Return offset past an ID3v2 header if present and fully inside `data`."""
    if len(data) >= 10 and data[:3] == b"ID3":
        flags = data[5]
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        total = 10 + size + (10 if (flags & 0x10) else 0)
        return total
    return 0


def parse_flac_streaminfo(data: bytes) -> AudioQualityInfo | None:
    """Parse FLAC STREAMINFO header from the first bytes of an audio stream or file."""
    if not data:
        return None

    offset = _skip_id3v2_offset(data)
    if offset >= len(data):
        return None

    view = data[offset:]
    if len(view) < 42 or view[:4] != b"fLaC":
        return None

    block_type = view[4] & 0x7F
    if block_type != 0:
        return None

    sample_rate_hz = (view[18] << 12) | (view[19] << 4) | (view[20] >> 4)
    channels = ((view[20] >> 1) & 0x07) + 1
    bits_per_sample = (((view[20] & 0x01) << 4) | (view[21] >> 4)) + 1
    total_samples = (
        ((view[21] & 0x0F) << 32)
        | (view[22] << 24)
        | (view[23] << 16)
        | (view[24] << 8)
        | view[25]
    )
    duration_sec = round(total_samples / sample_rate_hz, 2) if sample_rate_hz > 0 else None

    return AudioQualityInfo(
        is_flac=True,
        bits_per_sample=bits_per_sample,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        duration_sec=duration_sec,
        extension=".flac",
        mime_type="audio/flac",
    )


def detect_audio_extension(header_bytes: bytes, url: str = "", content_type: str = "") -> str:
    """Determine audio file extension from magic bytes first, never trusting misleading CDN MIME."""
    offset = _skip_id3v2_offset(header_bytes)
    if offset < len(header_bytes) and header_bytes[offset : offset + 4] == b"fLaC":
        return ".flac"

    if header_bytes[:4] == b"fLaC":
        return ".flac"
    if len(header_bytes) >= 12 and header_bytes[4:8] == b"ftyp":
        return ".m4a"
    if header_bytes[:4] == b"OggS":
        if b"OpusHead" in header_bytes[:48]:
            return ".opus"
        return ".ogg"
    if len(header_bytes) >= 12 and header_bytes[:4] == b"RIFF" and header_bytes[8:12] == b"WAVE":
        return ".wav"
    if header_bytes[:4] == b"MAC ":
        return ".ape"
    if header_bytes[:3] == b"ID3":
        return ".mp3"
    if len(header_bytes) >= 2 and header_bytes[0] == 0xFF and (header_bytes[1] & 0xE0) == 0xE0:
        if (header_bytes[1] & 0x06) != 0:
            return ".mp3"
        return ".aac"

    url_path = url.split("?", 1)[0].lower()
    for ext in (".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".ape"):
        if url_path.endswith(ext):
            return ext

    ct = (content_type or "").lower()
    if "flac" in ct:
        return ".flac"
    if "mp4" in ct or "m4a" in ct:
        return ".m4a"
    if "opus" in ct:
        return ".opus"
    if "ogg" in ct:
        return ".ogg"
    if "wav" in ct:
        return ".wav"
    if "mpeg" in ct or "mp3" in ct:
        return ".mp3"
    return ".flac"


def _parse_total_bytes(headers: httpx.Headers, status_code: int, reported_size: int | None) -> int | None:
    content_range = headers.get("Content-Range", "")
    match = _CONTENT_RANGE_RE.search(content_range)
    if match and match.group(1).isdigit():
        return int(match.group(1))

    if status_code == 200:
        content_len = headers.get("Content-Length", "")
        if content_len.isdigit():
            return int(content_len)

    if reported_size and reported_size > 0:
        return int(reported_size)
    return None


def probe_remote_audio(
    client: httpx.Client,
    url: str,
    reported_br: int | None = None,
    reported_size: int | None = None,
) -> AudioQualityInfo:
    """Probe the first bytes of a remote audio URL to read actual bit depth, sample rate, and byte size."""
    header_bytes = b""
    total_bytes = int(reported_size) if reported_size and reported_size > 0 else None
    content_type = ""

    with client.stream(
        "GET",
        url,
        headers={"Range": "bytes=0-127"},
        follow_redirects=True,
    ) as resp:
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        total_bytes = _parse_total_bytes(resp.headers, resp.status_code, reported_size)

        chunks: list[bytes] = []
        collected = 0
        for chunk in resp.iter_bytes(chunk_size=256):
            chunks.append(chunk)
            collected += len(chunk)
            if collected >= 256:
                break
        header_bytes = b"".join(chunks)[:256]

    flac_info = parse_flac_streaminfo(header_bytes)
    if flac_info is not None:
        flac_info.total_bytes = total_bytes
        flac_info.reported_br = reported_br
        return flac_info

    ct_main = (content_type or "").split(";", 1)[0].strip().lower()
    if ct_main in ("text/html", "application/json", "application/xml", "text/xml", "text/plain"):
        raise ValueError(f"非音訊串流回應 ({ct_main})")

    ext = detect_audio_extension(header_bytes, url=url, content_type=content_type)
    return AudioQualityInfo(
        is_flac=False,
        bits_per_sample=None,
        sample_rate_hz=None,
        channels=None,
        duration_sec=None,
        total_bytes=total_bytes,
        reported_br=reported_br,
        extension=ext,
        mime_type=_MIME_BY_EXT.get(ext, content_type.split(";")[0].strip()),
    )


def _first_tag_str(tags: object, keys: tuple[str, ...]) -> str:
    if tags is None:
        return ""
    for key in keys:
        try:
            val = tags.get(key)  # type: ignore[union-attr]
        except Exception:
            val = None
        if not val:
            continue
        if isinstance(val, (list, tuple)):
            first = val[0]
            if isinstance(first, tuple) and first:
                num = first[0]
                text = str(num).strip() if num else ""
            else:
                text = str(first).strip()
        else:
            text_attr = getattr(val, "text", None)
            if isinstance(text_attr, list) and text_attr:
                text = str(text_attr[0]).strip()
            else:
                text = str(val).strip()
        if text:
            return text
    return ""


def read_local_audio_info(path: Path) -> tuple[AudioQualityInfo, dict[str, str]]:
    """Read technical audio info and existing basic tags from a local audio file."""
    size = path.stat().st_size
    ext = path.suffix.lower()
    raw_head = b""
    with path.open("rb") as fh:
        raw_head = fh.read(128)

    flac_info = parse_flac_streaminfo(raw_head)
    from mutagen import File as MutagenFile

    audio = MutagenFile(path)

    if audio is None:
        detected_ext = ext or detect_audio_extension(raw_head)
        info = flac_info or AudioQualityInfo(
            is_flac=(detected_ext == ".flac"),
            total_bytes=size,
            extension=detected_ext,
            mime_type=_MIME_BY_EXT.get(detected_ext, ""),
        )
        info.total_bytes = size
        return info, {}

    stream_info = getattr(audio, "info", None)
    sample_rate = getattr(stream_info, "sample_rate", None)
    channels = getattr(stream_info, "channels", None)
    bits_per_sample = getattr(stream_info, "bits_per_sample", None)
    length = getattr(stream_info, "length", None)
    bitrate = getattr(stream_info, "bitrate", None)

    is_flac = (ext == ".flac") or (flac_info is not None)
    if flac_info is not None:
        bits_per_sample = bits_per_sample or flac_info.bits_per_sample
        sample_rate = sample_rate or flac_info.sample_rate_hz
        channels = channels or flac_info.channels
        length = length or flac_info.duration_sec

    quality = AudioQualityInfo(
        is_flac=is_flac,
        bits_per_sample=int(bits_per_sample) if bits_per_sample else None,
        sample_rate_hz=int(sample_rate) if sample_rate else None,
        channels=int(channels) if channels else None,
        duration_sec=round(float(length), 2) if length else None,
        total_bytes=size,
        reported_br=int(round(bitrate / 1000)) if bitrate else None,
        extension=ext or detect_audio_extension(raw_head),
        mime_type=_MIME_BY_EXT.get(ext, ""),
    )

    tags = getattr(audio, "tags", None)
    has_cover = bool(getattr(audio, "pictures", None))
    if not has_cover and tags is not None:
        try:
            if tags.get("covr") or tags.get("metadata_block_picture"):
                has_cover = True
            elif hasattr(tags, "keys"):
                has_cover = any(str(k).startswith("APIC") for k in tags.keys())
        except Exception:
            pass

    has_lyrics = bool(
        _first_tag_str(tags, ("LYRICS", "lyrics", "UNSYNCEDLYRICS", "\xa9lyr"))
    )
    if not has_lyrics and tags is not None and hasattr(tags, "keys"):
        try:
            for k in tags.keys():
                if str(k).startswith("USLT"):
                    val = tags.get(k)
                    txt = getattr(val, "text", val)
                    if str(txt or "").strip():
                        has_lyrics = True
                        break
        except Exception:
            pass

    meta = {
        "title": _first_tag_str(tags, ("TITLE", "title", "TIT2", "\xa9nam")),
        "artist": _first_tag_str(tags, ("ARTIST", "artist", "TPE1", "\xa9ART")),
        "album": _first_tag_str(tags, ("ALBUM", "album", "TALB", "\xa9alb")),
        "track_number": _first_tag_str(tags, ("TRACKNUMBER", "tracknumber", "TRCK", "trkn")),
        "year": _first_tag_str(tags, ("DATE", "date", "YEAR", "year", "TDRC", "TYER", "\xa9day")),
        "album_artist": _first_tag_str(tags, ("ALBUMARTIST", "albumartist", "TPE2", "aART")),
        "has_cover": "1" if has_cover else "",
        "has_lyrics": "1" if has_lyrics else "",
    }
    return quality, meta


def parse_filename_query(path: Path) -> tuple[str, str | None, str | None]:
    """Extract search query, optional expected artist, and optional expected title from a local filename."""
    stem = unicodedata.normalize("NFC", path.stem).strip()
    if not stem:
        return "", None, None

    # Strip track-number prefix only when clearly separated like "01. Song" or "01 - Song"
    cleaned = _TRACK_NUM_PREFIX_RE.sub("", stem).strip() or stem

    for sep in (" - ", " — ", " – "):
        if sep in cleaned:
            left, right = cleaned.split(sep, 1)
            artist = left.strip()
            title = right.strip()
            if artist and title:
                return f"{artist} {title}", artist, title

    return cleaned, None, cleaned
