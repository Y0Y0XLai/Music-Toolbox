"""Import playlists and track queues exported from GD Music Web / Solara JSON files."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from .models import GDTrack, normalize_gd_source_id

_NETEASE_PLAYLIST_URL_RE = re.compile(
    r"(?:music\.163\.com/(?:#/)?playlist\?[^#\s]*\bid=|playlist/)(\d{5,})",
    re.IGNORECASE,
)
_RAW_NUMERIC_ID_RE = re.compile(r"^\s*(\d{5,})\s*$")

_COLLECTION_KEYS = (
    "tracks",
    "songs",
    "playlist",
    "playlists",
    "favorites",
    "favourites",
    "liked",
    "queue",
    "history",
    "items",
    "list",
    "lists",
    "data",
)


def extract_netease_playlist_id(text: str) -> str | None:
    """Extract a numeric NetEase playlist ID from a URL or raw ID string."""
    raw = str(text or "").strip()
    if not raw:
        return None
    m_url = _NETEASE_PLAYLIST_URL_RE.search(raw)
    if m_url:
        return m_url.group(1)
    m_num = _RAW_NUMERIC_ID_RE.fullmatch(raw)
    if m_num:
        return m_num.group(1)
    return None


def _coerce_artists(raw: Any) -> list[str]:
    if isinstance(raw, str):
        parts = [unicodedata.normalize("NFC", p).strip() for p in re.split(r"[/,、;&]+", raw) if p.strip()]
        return parts
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("artist") or "").strip()
            else:
                name = str(item or "").strip()
            if name:
                out.append(unicodedata.normalize("NFC", name))
        return out
    return []


def _parse_track_entry(entry: dict[str, Any], *, default_source: str = "netease") -> GDTrack | None:
    raw_id = entry.get("id") or entry.get("song_id") or entry.get("track_id") or entry.get("mid")
    raw_name = entry.get("name") or entry.get("title") or entry.get("song_name")
    tid = str(raw_id or "").strip()
    name = unicodedata.normalize("NFC", str(raw_name or "")).strip()
    if not tid or not name:
        return None

    raw_src = str(entry.get("source") or entry.get("platform") or default_source).strip()
    source = normalize_gd_source_id(raw_src) or normalize_gd_source_id(default_source) or "netease"

    artists = _coerce_artists(entry.get("artist") if "artist" in entry else entry.get("artists"))
    raw_album = entry.get("album")
    if isinstance(raw_album, dict):
        album = unicodedata.normalize("NFC", str(raw_album.get("name") or "")).strip()
    else:
        album = unicodedata.normalize("NFC", str(raw_album or "")).strip()

    pic_id = str(entry.get("pic_id") or entry.get("picId") or entry.get("cover_id") or "").strip()
    lyric_id = str(entry.get("lyric_id") or entry.get("lyricId") or tid).strip()

    return GDTrack(
        id=tid,
        name=name,
        artists=artists,
        album=album,
        pic_id=pic_id,
        lyric_id=lyric_id,
        source=source,
    )


def _walk_payload(
    node: Any,
    *,
    default_source: str,
    seen: set[tuple[str, str]],
    out: list[GDTrack],
    depth: int = 0,
) -> None:
    if depth > 8:
        return
    if isinstance(node, list):
        for item in node:
            _walk_payload(item, default_source=default_source, seen=seen, out=out, depth=depth + 1)
        return
    if not isinstance(node, dict):
        return

    if ("id" in node or "song_id" in node or "track_id" in node) and (
        "name" in node or "title" in node or "song_name" in node
    ):
        has_nested_tracks = any(isinstance(node.get(k), (list, dict)) for k in ("tracks", "songs", "items", "list"))
        if not has_nested_tracks:
            track = _parse_track_entry(node, default_source=default_source)
            if track is not None:
                key = (track.source, track.id)
                if key not in seen:
                    seen.add(key)
                    out.append(track)
            return

    node_source = normalize_gd_source_id(str(node.get("source") or "")) or default_source
    for key in _COLLECTION_KEYS:
        if key in node:
            _walk_payload(node[key], default_source=node_source, seen=seen, out=out, depth=depth + 1)


def parse_gd_export_payload(payload: Any, *, default_source: str = "netease") -> list[GDTrack]:
    """Parse tracks from GD Web / Solara JSON exports (list, playlist object, or config bundle)."""
    seen: set[tuple[str, str]] = set()
    tracks: list[GDTrack] = []
    _walk_payload(payload, default_source=default_source, seen=seen, out=tracks)
    return tracks


def load_gd_export_file(path: Path, *, default_source: str = "netease") -> list[GDTrack]:
    """Read and parse a GD Web / Solara JSON file from disk into deduplicated ``GDTrack`` items."""
    if not path.is_file():
        raise FileNotFoundError(f"找不到匯入檔案: {path}")
    raw_text = path.read_text(encoding="utf-8-sig")
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"無法解析 JSON 檔案 ({path.name}): {exc}") from exc
    return parse_gd_export_payload(payload, default_source=default_source)
