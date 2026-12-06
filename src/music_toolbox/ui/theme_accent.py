"""Dynamic accent QSS overlay decoupling and compact media badge formatters."""

from __future__ import annotations

from functools import lru_cache

from ..models import AudioQualityInfo
from .theme import build_accent_qss, build_static_base_qss


@lru_cache(maxsize=12)
def get_static_base_qss(
    *,
    is_dark: bool,
    preset: str = "default",
    base_font_px: int = 12,
) -> str:
    """Build and cache the heavy structural base QSS independent of cover-adaptive accent color."""
    return build_static_base_qss(
        is_dark=is_dark,
        preset=preset,
        base_font_px=base_font_px,
    )


def build_accent_overlay_qss(*, accent_hex: str, is_dark: bool, preset: str = "default") -> str:
    """Build the complete dynamic accent override stylesheet for fast, fully consistent track switching."""
    return build_accent_qss(is_dark=is_dark, accent_hex=accent_hex, preset=preset)


def compose_fast_theme_qss(
    *,
    is_dark: bool,
    accent_hex: str,
    preset: str = "default",
    base_font_px: int = 12,
) -> str:
    """Combine cached static structural QSS with the complete dynamic accent layer."""
    base = get_static_base_qss(is_dark=is_dark, preset=preset, base_font_px=base_font_px)
    overlay = build_accent_overlay_qss(accent_hex=accent_hex, is_dark=is_dark, preset=preset)
    return f"{base}\n/* Dynamic Accent Overlay */\n{overlay}"


def format_cover_badge_text(
    width: int,
    height: int,
    *,
    is_original: bool = True,
    transcoded: bool = False,
) -> str:
    """Format a compact cover corner badge such as ``原圖 3000×3000`` or ``轉檔 2048×2048``."""
    if width <= 0 or height <= 0:
        return ""
    prefix = "轉檔" if transcoded else ("原圖" if is_original else "封面")
    return f"{prefix} {width}×{height}"


def format_audio_badge_text(quality: AudioQualityInfo | None) -> str:
    """Format a compact audio quality badge such as ``真 24-bit``, ``FLAC``, or ``320K``."""
    if quality is None:
        return ""
    if quality.is_24bit_lossless:
        return "真 24-bit"
    if quality.is_flac:
        return "FLAC"
    if quality.reported_br:
        return f"{quality.reported_br}K"
    return (quality.extension or "").lstrip(".").upper()
