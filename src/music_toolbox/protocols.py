"""Structural typing protocols decoupling pipeline and UI controllers from concrete implementations."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from .models import CoverArt, GDTrack


@runtime_checkable
class MusicSourceProvider(Protocol):
    """Minimal interface required by MusicPipeline for searching, probing, and downloading tracks."""

    def search(
        self,
        keyword: str,
        source: str = "netease",
        count: int = 10,
        page: int = 1,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]: ...

    def search_sources(
        self,
        keyword: str,
        sources: Sequence[str],
        count: int = 8,
        expected_artist: str | None = None,
        expected_title: str | None = None,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> list[GDTrack]: ...

    def get_audio_url(
        self,
        source: str,
        track_id: str,
        br: int = 999,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
        *,
        bypass_cache: bool = False,
    ) -> tuple[str, int, int]: ...

    def probe_track_audio(
        self,
        track: GDTrack,
        br: int = 999,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> GDTrack: ...

    def get_best_cover(
        self,
        source: str,
        pic_id: str,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> CoverArt | None: ...

    def download_audio(
        self,
        url: str,
        dest_path: Path,
        progress_cb: Callable[[int, int | None], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Path: ...

    def get_original_lyric(
        self,
        source: str,
        lyric_id: str,
        cancel_event: threading.Event | None = None,
        wait_cb: Callable[[float], None] | None = None,
    ) -> str: ...

    def close(self) -> None: ...
