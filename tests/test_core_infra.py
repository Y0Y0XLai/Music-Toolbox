"""Unit tests for PR 1 core infrastructure: io_utils, image_ops, schema migration, logging, and protocols."""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path

import pytest

from music_toolbox.config import (
    SETTINGS_SCHEMA_VERSION,
    load_settings,
    migrate_settings_dict,
    save_settings,
)
from music_toolbox.gd_client import GDClient
from music_toolbox.image_ops import inspect_image_header
from music_toolbox.io_utils import (
    atomic_copy_and_transform,
    atomic_replace,
    atomic_write_bytes,
    atomic_write_json,
)
from music_toolbox.logging_setup import get_log_dir, get_log_file, setup_logging
from music_toolbox.models import AppSettings, CloseBehavior, GDQueueItem, GDTrack
from music_toolbox.protocols import MusicSourceProvider
from music_toolbox.task_store import (
    TASKS_SCHEMA_VERSION,
    load_task_queue,
    migrate_task_payload,
    save_task_queue,
)

_PROG_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj"
    "/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wgARCAAgACADASIAAhEBAxEB"
    "/8QAFQABAQAAAAAAAAAAAAAAAAAAAAT/xAAWAQEBAQAAAAAAAAAAAAAAAAAAAgb/2gAMAwEAAhADEAAAAZBeoAAA/8QAFBABAAAAAAAAAAAAAAAAAAAAQP"
    "/aAAgBAQABBQIH/8QAFBEBAAAAAAAAAAAAAAAAAAAAIP/aAAgBAwEBPwEf/8QAFBEBAAAAAAAAAAAAAAAAAAAAIP/aAAgBAgEBPwEf"
    "/8QAFBABAAAAAAAAAAAAAAAAAAAAQP/aAAgBAQAGPwIH/8QAFBABAAAAAAAAAAAAAAAAAAAAQP/aAAgBAQABPyEH"
    "/9oADAMBAAIAAwAAABDzzzz/xAAUEQEAAAAAAAAAAAAAAAAAAAAg/9oACAEDAQE/EB//xAAUEQEAAAAAAAAAAAAAAAAAAAAg"
    "/9oACAECAQE/EB//xAAUEAEAAAAAAAAAAAAAAAAAAABA/9oACAEBAAE/EAf/2Q=="
)
_CMYK_JPEG = base64.b64decode(
    "/9j/7gAOQWRvYmUAZAAAAAAA/9sAQwAGBAUGBQQGBgUGBwcGCAoQCgoJCQoUDg8MEBcUGBgXFBYWGh0lHxobIxwWFiAsICMmJykqKRkfLTAtKDAlKCko"
    "/8AAFAgAIAAgBEMRAE0RAFkRAEsRAP/EAB8AAAEFAQEBAQEBAAAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIBAwMCBAMFBQQEAAABfQECAwAEEQUSITFBBhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrCw8TFxsfIycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v"
    "/aAA4EQwBNAFkASwAAPwD6przivHq+qaKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKK//2Q=="
)
_WEBP_SAMPLE = base64.b64decode(
    "UklGRkgAAABXRUJQVlA4IDwAAABQAwCdASogACAAPm00lkekIyIhKAgAgA2JZQDLWoAAYt/sAAD7jv9CjZRMU//6aR/xpH/GkfKmah/oAAA="
)


def test_atomic_write_and_permission_retry(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "data.json"
    atomic_write_json(target, {"ok": True, "v": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True, "v": 1}

    # Transient PermissionError during os.replace succeeds after retries
    src = tmp_path / "staged.bin"
    dest = tmp_path / "final.bin"
    src.write_bytes(b"payload")
    attempts = {"n": 0}
    real_replace = os.replace

    def flaky_replace(a, b):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("simulated AV lock")
        return real_replace(a, b)

    monkeypatch.setattr(os, "replace", flaky_replace)
    atomic_replace(src, dest, retries=4, base_delay_sec=0.001)
    assert attempts["n"] == 3
    assert dest.read_bytes() == b"payload"
    assert not src.exists()


def test_atomic_copy_and_transform_cleans_temp_on_error(tmp_path: Path) -> None:
    src = tmp_path / "orig.bin"
    src.write_bytes(b"original")

    def boom(tmp_file: Path) -> None:
        tmp_file.write_bytes(b"corrupted")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        atomic_copy_and_transform(src, src, boom)

    assert src.read_bytes() == b"original"
    assert [p for p in tmp_path.iterdir() if p.name.startswith(".mtb_tmp_")] == []


def test_atomic_write_bytes_overwrites_cleanly(tmp_path: Path) -> None:
    p = tmp_path / "sub" / "file.bin"
    atomic_write_bytes(p, b"first", fsync=False)
    assert p.read_bytes() == b"first"
    atomic_write_bytes(p, b"second", fsync=False)
    assert p.read_bytes() == b"second"


def test_inspect_image_header_detects_progressive_cmyk_webp_and_png() -> None:
    prog = inspect_image_header(_PROG_JPEG)
    assert prog.fmt == "JPEG"
    assert prog.mime == "image/jpeg"
    assert (prog.width, prog.height) == (32, 32)
    assert prog.is_progressive is True
    assert prog.is_cmyk is False

    cmyk = inspect_image_header(_CMYK_JPEG)
    assert cmyk.fmt == "JPEG"
    assert cmyk.mime == "image/jpeg"
    assert (cmyk.width, cmyk.height) == (32, 32)
    assert cmyk.is_cmyk is True

    webp = inspect_image_header(_WEBP_SAMPLE)
    assert webp.fmt == "WEBP"
    assert webp.mime == "image/webp"

    # Minimal 1x1 RGBA PNG header (color_type=6 -> has_alpha=True)
    png_rgba_hdr = (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        b"\x00\x00\x00\x10\x00\x00\x00\x20"
        b"\x08\x06\x00\x00\x00"
    )
    png = inspect_image_header(png_rgba_hdr)
    assert png.fmt == "PNG"
    assert (png.width, png.height) == (16, 32)
    assert png.has_alpha is True


def test_settings_and_tasks_schema_version_and_legacy_migration(tmp_path: Path) -> None:
    # Settings: save writes schema_version, legacy v0 migrates cleanly
    cfg = tmp_path / "settings.json"
    save_settings(AppSettings(output_dir=str(tmp_path / "out")), path=cfg)
    raw_cfg = json.loads(cfg.read_text(encoding="utf-8"))
    assert raw_cfg["schema_version"] == SETTINGS_SCHEMA_VERSION

    migrated = migrate_settings_dict({"minimize_to_tray": True})
    assert migrated["schema_version"] == SETTINGS_SCHEMA_VERSION
    assert migrated["close_behavior"] == CloseBehavior.MINIMIZE_TO_TRAY.value

    cfg.write_text(json.dumps({"minimize_to_tray": True}), encoding="utf-8")
    loaded_cfg = load_settings(path=cfg)
    assert loaded_cfg.close_behavior == CloseBehavior.MINIMIZE_TO_TRAY

    # Tasks: save writes schema_version wrapper, legacy v0 list loads cleanly
    tasks_path = tmp_path / "tasks.json"
    track = GDTrack(id="1", name="Song", artists=["Singer"], album="Alb", pic_id="p", lyric_id="1", source="netease")
    save_task_queue([GDQueueItem(track=track, candidates=[track])], path=tasks_path)
    raw_tasks = json.loads(tasks_path.read_text(encoding="utf-8"))
    assert isinstance(raw_tasks, dict)
    assert raw_tasks["schema_version"] == TASKS_SCHEMA_VERSION
    assert len(raw_tasks["items"]) == 1
    assert len(load_task_queue(path=tasks_path)) == 1

    # Legacy v0 bare-list format
    tasks_path.write_text(json.dumps(raw_tasks["items"]), encoding="utf-8")
    assert len(migrate_task_payload(raw_tasks["items"])) == 1
    reloaded_legacy = load_task_queue(path=tasks_path)
    assert len(reloaded_legacy) == 1
    assert reloaded_legacy[0].track.name == "Song"


def test_logging_setup_creates_rotating_log_idempotently(tmp_path: Path) -> None:
    log_path = setup_logging(app_root=tmp_path, install_excepthook=False)
    assert log_path == get_log_file(tmp_path)
    assert log_path.parent == get_log_dir(tmp_path)

    # Calling twice must not duplicate handlers
    setup_logging(app_root=tmp_path, install_excepthook=False)
    logger = logging.getLogger("music_toolbox")
    mtb_handlers = [h for h in logger.handlers if getattr(h, "_mtb_rotating_file_handler", False)]
    assert len(mtb_handlers) == 1

    logger.info("PR1 rotating log verification")
    for h in mtb_handlers:
        h.flush()
    assert "PR1 rotating log verification" in log_path.read_text(encoding="utf-8")


def test_gd_client_conforms_to_music_source_provider_protocol() -> None:
    client = GDClient(min_interval_sec=0.0)
    try:
        assert isinstance(client, MusicSourceProvider)
    finally:
        client.close()
