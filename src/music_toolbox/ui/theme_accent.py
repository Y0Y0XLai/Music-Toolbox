"""Dynamic accent QSS overlay decoupling and caching."""

from __future__ import annotations

from functools import lru_cache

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
