"""Zero-dependency transfer speed estimator and byte/rate display formatters."""

from __future__ import annotations

import time


class SpeedTracker:
    """Rolling exponential-moving-average throughput estimator for downloads."""

    def __init__(self) -> None:
        self._last_bytes: int = 0
        self._last_time: float | None = None
        self._ema_bps: float = 0.0

    def reset(self) -> None:
        self._last_bytes = 0
        self._last_time = None
        self._ema_bps = 0.0

    def update(self, downloaded_bytes: int, now: float | None = None) -> float:
        t = time.monotonic() if now is None else float(now)
        if self._last_time is None or downloaded_bytes < self._last_bytes:
            self._last_bytes = max(0, downloaded_bytes)
            self._last_time = t
            return self._ema_bps
        dt = t - self._last_time
        if dt < 0.05:
            return self._ema_bps
        delta = max(0, downloaded_bytes - self._last_bytes)
        inst = delta / dt
        self._ema_bps = inst if self._ema_bps <= 0.0 else (0.35 * inst + 0.65 * self._ema_bps)
        self._last_bytes = downloaded_bytes
        self._last_time = t
        return self._ema_bps


def format_speed(bps: float) -> str:
    """Format byte-per-second throughput for compact status bar display."""
    if bps <= 0:
        return "0 B/s"
    if bps < 1024:
        return f"{int(bps)} B/s"
    if bps < 1024 * 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps / (1024 * 1024):.1f} MB/s"


def format_bytes(num_bytes: int) -> str:
    """Format a byte count cleanly using KiB/MiB/GiB-compatible binary units."""
    if num_bytes <= 0:
        return "0 B"
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def format_eta(remaining_bytes: int, speed_bps: float) -> str:
    """Format remaining download ETA into a compact Traditional Chinese string."""
    if remaining_bytes <= 0 or speed_bps <= 1.0:
        return ""
    sec = int(round(remaining_bytes / speed_bps))
    if sec < 60:
        return f"約 {max(1, sec)} 秒"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"約 {mins} 分 {rem:02d} 秒"
    hrs, mins = divmod(mins, 60)
    return f"約 {hrs} 小時 {mins:02d} 分"
