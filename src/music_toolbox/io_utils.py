"""Unified atomic file I/O helpers with Windows transient-lock retry."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


def atomic_replace(
    src: Path,
    dest: Path,
    *,
    retries: int = 5,
    base_delay_sec: float = 0.04,
) -> None:
    """Atomically replace ``dest`` with ``src``, retrying briefly on Windows transient locks."""
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            os.replace(src, dest)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(base_delay_sec * (2**attempt))


def atomic_write_bytes(
    target: Path,
    data: bytes,
    *,
    prefix: str = ".mtb_tmp_",
    suffix: str = ".tmp",
    fsync: bool = True,
) -> Path:
    """Write ``data`` to a same-directory temp file and atomically replace ``target``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        atomic_replace(tmp_path, target)
        return target
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_text(
    target: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    prefix: str = ".mtb_tmp_",
    suffix: str = ".tmp",
    fsync: bool = True,
) -> Path:
    """Atomically write UTF-8 text into ``target``."""
    return atomic_write_bytes(
        target,
        text.encode(encoding),
        prefix=prefix,
        suffix=suffix,
        fsync=fsync,
    )


def atomic_write_json(
    target: Path,
    payload: Any,
    *,
    prefix: str = ".mtb_tmp_",
    fsync: bool = True,
) -> Path:
    """Atomically serialize ``payload`` as indented UTF-8 JSON into ``target``."""
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    return atomic_write_text(
        target,
        content,
        encoding="utf-8",
        prefix=prefix,
        suffix=".json",
        fsync=fsync,
    )


def atomic_copy_and_transform(
    src: Path,
    dest: Path,
    transform_fn: Callable[[Path], None],
    *,
    prefix: str = ".mtb_tmp_",
) -> Path:
    """Copy ``src`` to a temp sibling of ``dest``, run ``transform_fn``, then atomically replace ``dest``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    suffix = dest.suffix or src.suffix or ".tmp"
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(src, tmp_path)
        transform_fn(tmp_path)
        atomic_replace(tmp_path, dest)
        return dest
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
