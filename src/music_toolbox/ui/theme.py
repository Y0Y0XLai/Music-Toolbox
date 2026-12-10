"""Cohesive multi-preset Light/Dark QSS theme builder and cover accent extractor."""

from __future__ import annotations

import colorsys
import re
import sys
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..image_ops import sample_rgb_pixels
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import QApplication

DEFAULT_LIGHT_ACCENT = "#007AFF"
DEFAULT_DARK_ACCENT = "#0A84FF"
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

THEME_PRESET_OPTIONS: tuple[tuple[str, str], ...] = (
    ("default", "Default"),
    ("oled", "OLED"),
    ("nord", "Nord"),
)

# Unified theme catalog: (theme_id, display_label, theme_mode, theme_preset)
UNIFIED_THEME_OPTIONS: tuple[tuple[str, str, str, str], ...] = (
    ("system", "System", "system", "default"),
    ("light", "Light", "light", "default"),
    ("dark", "Dark", "dark", "default"),
    ("oled", "OLED", "dark", "oled"),
    ("nord", "Nord", "dark", "nord"),
)

ACCENT_COLOR_OPTIONS: tuple[tuple[str, str], ...] = (
    ("", "Default"),
    ("#007AFF", "Blue"),
    ("#AF52DE", "Purple"),
    ("#FF2D55", "Pink"),
    ("#FF3B30", "Red"),
    ("#FF9500", "Orange"),
    ("#34C759", "Green"),
    ("#30B0C7", "Teal"),
    ("#8E8E93", "Graphite"),
)


@dataclass(frozen=True, slots=True)
class ThemePalette:
    """Resolved palette tokens for the desktop UI."""

    preset: str
    is_dark: bool
    bg: str
    chrome: str
    card: str
    surface2: str
    hover: str
    nav_hover: str
    nav_selected: str
    border: str
    hairline: str
    text: str
    muted: str
    text_tertiary: str
    accent: str
    success: str
    warning: str
    info: str
    error: str
    radius_sm: int
    radius_md: int
    radius_lg: int


def detect_system_dark_mode(app: QApplication | None = None) -> bool:
    """Detect OS dark theme preference via Qt colorScheme or Windows registry fallback."""
    _ = app
    try:
        scheme = QGuiApplication.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    except Exception:
        pass

    if sys.platform == "win32":
        try:
            import winreg

            key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(val) == 0
        except Exception:
            pass
    return False


def resolve_is_dark(theme_mode: str, app: QApplication | None = None, *, preset: str = "default") -> bool:
    """Resolve explicit or system-following theme setting into a boolean dark flag."""
    if theme_mode == "dark":
        return True
    if theme_mode == "light":
        return False
    if preset in ("oled", "midnight_blue", "nord"):
        return True
    if preset == "warm_light":
        return False
    return detect_system_dark_mode(app)


def theme_id_from_settings(theme_mode: str, theme_preset: str) -> str:
    """Map `(theme_mode, theme_preset)` pair to one of the active unified theme IDs."""
    if theme_preset == "oled":
        return "oled"
    if theme_preset == "nord":
        return "nord"
    if theme_mode == "dark":
        return "dark"
    if theme_mode == "light":
        return "light"
    if theme_preset == "midnight_blue":
        return "dark"
    if theme_preset == "warm_light":
        return "light"
    return "system"


def settings_from_theme_id(theme_id: str) -> tuple[str, str]:
    """Decode one unified theme ID into `(theme_mode, theme_preset)`."""
    for tid, _label, mode, preset in UNIFIED_THEME_OPTIONS:
        if tid == theme_id:
            return mode, preset
    return "system", "default"


def theme_label_for_settings(theme_mode: str, theme_preset: str) -> str:
    """Return short user-facing English label for active `(theme_mode, theme_preset)`."""
    tid = theme_id_from_settings(theme_mode, theme_preset)
    for opt_id, label, _mode, _preset in UNIFIED_THEME_OPTIONS:
        if opt_id == tid:
            return label
    return "System"


def _srgb_channel_lum(val_01: float) -> float:
    return val_01 / 12.92 if val_01 <= 0.03928 else ((val_01 + 0.055) / 1.055) ** 2.4


def _contrast_with_white(r: float, g: float, b: float) -> float:
    lum = 0.2126 * _srgb_channel_lum(r) + 0.7152 * _srgb_channel_lum(g) + 0.0722 * _srgb_channel_lum(b)
    return 1.05 / (lum + 0.05)


def _hex_to_rgb_int(hex_color: str) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) != 6:
        return (59, 130, 246)
    return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)


def accent_fg_hex(accent_hex: str) -> str:
    """Return high-contrast foreground hex (`#09090B` or `#FFFFFF`) for `accent_hex` fills."""
    r, g, b = _hex_to_rgb_int(accent_hex)
    return "#09090B" if _contrast_with_white(r / 255.0, g / 255.0, b / 255.0) < 3.4 else "#FFFFFF"


def _darken_hex(hex_color: str, factor: float = 0.84) -> str:
    r, g, b = _hex_to_rgb_int(hex_color)
    return f"#{max(0, int(r * factor)):02X}{max(0, int(g * factor)):02X}{max(0, int(b * factor)):02X}"


def _tint_rgba(hex_color: str, alpha: float) -> str:
    r, g, b = _hex_to_rgb_int(hex_color)
    return f"rgba({r}, {g}, {b}, {alpha:.2f})"


def resolve_theme_palette(
    *,
    is_dark: bool,
    preset: str = "default",
    accent_hex: str | None = None,
) -> ThemePalette:
    """Build a complete ThemePalette matching `is_dark`, `preset`, and optional adaptive accent."""
    if preset == "oled":
        return ThemePalette(
            preset="oled",
            is_dark=True,
            bg="#000000",
            chrome="#000000",
            card="#0C0C0E",
            surface2="#141417",
            hover="#1C1C21",
            nav_hover="#121215",
            nav_selected="#1C1C20",
            border="#27272C",
            hairline="#1B1B1F",
            text="#F5F5F7",
            muted="#9A9AA2",
            text_tertiary="#6C6C74",
            accent=accent_hex or DEFAULT_DARK_ACCENT,
            success="#30D158",
            warning="#FFD60A",
            info="#0A84FF",
            error="#FF453A",
            radius_sm=4,
            radius_md=8,
            radius_lg=12,
        )

    if preset == "graphite":
        if is_dark:
            pal = ThemePalette(
                preset="graphite",
                is_dark=True,
                bg="#16181D",
                chrome="#121317",
                card="#1B1E25",
                surface2="#1D2027",
                hover="#222630",
                nav_hover="#16181D",
                nav_selected="#1D2027",
                border="#2A2F3B",
                hairline="#222630",
                text="#ECEEF2",
                muted="#9AA2B2",
                text_tertiary="#747B8B",
                accent=accent_hex or "#23C4F8",
                success="#25E192",
                warning="#FFCC56",
                info="#23C4F8",
                error="#F87171",
                radius_sm=4,
                radius_md=8,
                radius_lg=12,
            )
            return pal
        return ThemePalette(
            preset="graphite",
            is_dark=False,
            bg="#F9F9FB",
            chrome="#F3F4F8",
            card="#FFFFFF",
            surface2="#EFF0F3",
            hover="#EAECEF",
            nav_hover="#EFF0F3",
            nav_selected="#E7E8EC",
            border="#DCDFE6",
            hairline="#EFF0F3",
            text="#1E1F24",
            muted="#6B6E78",
            text_tertiary="#80828D",
            accent=accent_hex or "#0EA5D9",
            success="#1EB475",
            warning="#D99A00",
            info="#0EA5D9",
            error="#DC2626",
            radius_sm=4,
            radius_md=8,
            radius_lg=12,
        )

    if preset == "midnight_blue" and is_dark:
        return ThemePalette(
            preset="midnight_blue",
            is_dark=True,
            bg="#0F172A",
            chrome="#0B1120",
            card="#1E293B",
            surface2="#273549",
            hover="#2D3C53",
            nav_hover="#162033",
            nav_selected="#1E293B",
            border="#334155",
            hairline="#243044",
            text="#F1F5F9",
            muted="#94A3B8",
            text_tertiary="#64748B",
            accent=accent_hex or "#38BDF8",
            success="#34D399",
            warning="#FBBF24",
            info="#38BDF8",
            error="#F87171",
            radius_sm=4,
            radius_md=8,
            radius_lg=12,
        )

    if preset == "nord" and is_dark:
        return ThemePalette(
            preset="nord",
            is_dark=True,
            bg="#2E3440",
            chrome="#272C36",
            card="#3B4252",
            surface2="#434C5E",
            hover="#4C566A",
            nav_hover="#343B48",
            nav_selected="#434C5E",
            border="#4C566A",
            hairline="#3E4656",
            text="#ECEFF4",
            muted="#D8DEE9",
            text_tertiary="#9AA5B8",
            accent=accent_hex or "#88C0D0",
            success="#A3BE8C",
            warning="#EBCB8B",
            info="#88C0D0",
            error="#BF616A",
            radius_sm=4,
            radius_md=8,
            radius_lg=12,
        )

    if preset == "warm_light" and not is_dark:
        return ThemePalette(
            preset="warm_light",
            is_dark=False,
            bg="#FAF8F5",
            chrome="#F4F0EA",
            card="#FFFFFF",
            surface2="#F1ECE4",
            hover="#EAE3D8",
            nav_hover="#F1ECE4",
            nav_selected="#E6DFD3",
            border="#E2D9CC",
            hairline="#EFE9DF",
            text="#1F1A14",
            muted="#71685C",
            text_tertiary="#948A7C",
            accent=accent_hex or "#D97706",
            success="#15803D",
            warning="#B45309",
            info="#0284C7",
            error="#DC2626",
            radius_sm=4,
            radius_md=8,
            radius_lg=12,
        )

    if is_dark:
        return ThemePalette(
            preset="default",
            is_dark=True,
            bg="#1C1C1E",
            chrome="#161618",
            card="#2C2C2E",
            surface2="#323236",
            hover="#3A3A3E",
            nav_hover="#242428",
            nav_selected="#2E2E34",
            border="#424246",
            hairline="#2C2C30",
            text="#F5F5F7",
            muted="#98989F",
            text_tertiary="#6E6E73",
            accent=accent_hex or DEFAULT_DARK_ACCENT,
            success="#30D158",
            warning="#FFD60A",
            info="#0A84FF",
            error="#FF453A",
            radius_sm=4,
            radius_md=8,
            radius_lg=12,
        )

    return ThemePalette(
        preset="default",
        is_dark=False,
        bg="#FFFFFF",
        chrome="#F5F5F7",
        card="#FFFFFF",
        surface2="#F2F2F7",
        hover="#E8E8ED",
        nav_hover="#EAEAEF",
        nav_selected="#E2E2E8",
        border="#D8D8DF",
        hairline="#E8E8EE",
        text="#1D1D1F",
        muted="#6E6E73",
        text_tertiary="#8E8E93",
        accent=accent_hex or DEFAULT_LIGHT_ACCENT,
        success="#34C759",
        warning="#FF9F0A",
        info="#007AFF",
        error="#FF3B30",
        radius_sm=4,
        radius_md=8,
        radius_lg=12,
    )


def resolve_effective_accent(
    *,
    is_dark: bool,
    preset: str = "default",
    accent_color: str = "",
    adaptive_accent: bool = False,
    cover_bytes: bytes | None = None,
) -> str:
    """Resolve the active accent color in priority: cover adaptive -> explicit swatch -> preset default."""
    if adaptive_accent and cover_bytes:
        return extract_cover_accent(cover_bytes, is_dark=is_dark)
    cleaned = accent_color.strip() if isinstance(accent_color, str) else ""
    if _HEX_COLOR_RE.fullmatch(cleaned):
        return cleaned.upper()
    return resolve_theme_palette(is_dark=is_dark, preset=preset).accent


def _prune_icon_cache_dir(cache_dir: Path, max_files: int = 64) -> None:
    try:
        pngs = [p for p in cache_dir.iterdir() if p.is_file() and p.suffix.lower() == ".png"]
        if len(pngs) <= max_files:
            return
        pngs.sort(key=lambda p: p.stat().st_mtime)
        for stale in pngs[: len(pngs) - max_files]:
            stale.unlink(missing_ok=True)
    except Exception:
        pass


@lru_cache(maxsize=64)
def _qss_icon_url(kind: str, color_hex: str) -> str:
    """Render and cache a smooth antialiased QSS sub-control icon via QImage/QPainter."""
    r, g, b = _hex_to_rgb_int(color_hex)
    tag = f"{r:02X}{g:02X}{b:02X}"
    cache_dir = Path(tempfile.gettempdir()) / "music_toolbox_ui_icons"
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{kind}_{tag}.png"
    if not path.is_file():
        size = 48
        img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        col = QColor(r, g, b, 255)
        if kind in ("chevron_down", "chevron_up", "check"):
            pen = QPen(col, 6.0 if kind == "check" else 5.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            poly = QPainterPath()
            if kind == "chevron_down":
                poly.moveTo(12.0, 19.0)
                poly.lineTo(24.0, 31.0)
                poly.lineTo(36.0, 19.0)
            elif kind == "chevron_up":
                poly.moveTo(12.0, 29.0)
                poly.lineTo(24.0, 17.0)
                poly.lineTo(36.0, 29.0)
            else:
                poly.moveTo(10.0, 25.0)
                poly.lineTo(19.0, 34.0)
                poly.lineTo(38.0, 14.0)
            painter.drawPath(poly)
        elif kind == "radio_dot":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(col)
            painter.drawEllipse(QPointF(24.0, 24.0), 10.0, 10.0)
        painter.end()
        img.scaled(
            24,
            24,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ).save(str(path), "PNG")
        _prune_icon_cache_dir(cache_dir, max_files=64)
    return path.as_posix()


def extract_cover_accent(cover_bytes: bytes | None, *, is_dark: bool) -> str:
    """Extract a crisp, WCAG-readable dominant accent hex color from cover artwork."""
    fallback = DEFAULT_DARK_ACCENT if is_dark else DEFAULT_LIGHT_ACCENT
    if not cover_bytes:
        return fallback
    try:
        pixels = sample_rgb_pixels(cover_bytes, size=32)
    except Exception:
        return fallback

    buckets: list[float] = [0.0] * 24
    bucket_samples: list[list[tuple[float, float]]] = [[] for _ in range(24)]
    for pr, pg, pb in pixels:
        r, g, b = pr / 255.0, pg / 255.0, pb / 255.0
        h, s, v = colorsys.rgb_to_hsv(r, g, b)
        if s < 0.22 or v < 0.15 or v > 0.96:
            continue
        weight = s * min(v, 0.9)
        idx = int(h * 24) % 24
        buckets[idx] += weight
        bucket_samples[idx].append((h, s))

    best_idx = max(range(24), key=buckets.__getitem__)
    if buckets[best_idx] <= 0.05 or not bucket_samples[best_idx]:
        return fallback

    samples = bucket_samples[best_idx]
    avg_h = sum(h for h, _ in samples) / len(samples)
    avg_s = sum(s for _, s in samples) / len(samples)
    norm_s = max(0.56, min(0.86, avg_s))
    norm_v = 0.80 if is_dark else 0.72

    r, g, b = colorsys.hsv_to_rgb(avg_h, norm_s, norm_v)
    while _contrast_with_white(r, g, b) < 4.5 and norm_v > 0.36:
        norm_v -= 0.04
        r, g, b = colorsys.hsv_to_rgb(avg_h, norm_s, norm_v)

    return f"#{int(round(r * 255)):02X}{int(round(g * 255)):02X}{int(round(b * 255)):02X}"


def lyric_highlight_colors(*, is_dark: bool, accent_hex: str) -> tuple[QColor, QColor]:
    """Return subtle tinted background and high-contrast text color for active synced lyric lines."""
    r, g, b = _hex_to_rgb_int(accent_hex)
    if is_dark:
        return QColor(r, g, b, 78), QColor("#F8FAFC")
    return QColor(r, g, b, 34), QColor("#09090B")


def build_qt_palette(pal: ThemePalette) -> QPalette:
    """Build explicit Active/Inactive/Disabled QPalette so Fusion popups match theme contrast."""
    qt_pal = QPalette()
    bg = QColor(pal.bg)
    card = QColor(pal.card)
    alt = QColor(pal.surface2)
    text = QColor(pal.text)
    muted = QColor(pal.muted)
    disabled = QColor(pal.text_tertiary)
    accent = QColor(pal.accent)
    accent_fg = QColor(accent_fg_hex(pal.accent))
    for grp in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        qt_pal.setColor(grp, QPalette.ColorRole.Window, bg)
        qt_pal.setColor(grp, QPalette.ColorRole.WindowText, text)
        qt_pal.setColor(grp, QPalette.ColorRole.Base, card)
        qt_pal.setColor(grp, QPalette.ColorRole.AlternateBase, alt)
        qt_pal.setColor(grp, QPalette.ColorRole.ToolTipBase, card)
        qt_pal.setColor(grp, QPalette.ColorRole.ToolTipText, text)
        qt_pal.setColor(grp, QPalette.ColorRole.Text, text)
        qt_pal.setColor(grp, QPalette.ColorRole.Button, card)
        qt_pal.setColor(grp, QPalette.ColorRole.ButtonText, text)
        qt_pal.setColor(grp, QPalette.ColorRole.Highlight, accent)
        qt_pal.setColor(grp, QPalette.ColorRole.HighlightedText, accent_fg)
        qt_pal.setColor(grp, QPalette.ColorRole.PlaceholderText, muted)
    qt_pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    qt_pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    qt_pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
    return qt_pal


@lru_cache(maxsize=16)
def build_static_base_qss(
    *,
    is_dark: bool,
    preset: str = "default",
    base_font_px: int = 12,
) -> str:
    """Build and cache the accent-independent structural QSS for a theme preset and font scale."""
    pal = resolve_theme_palette(is_dark=is_dark, preset=preset)
    fs = 14 if base_font_px == 14 else 12

    if pal.is_dark:
        hi_res_bg, hi_res_fg, hi_res_bd, hi_res_hover = "#064E3B", "#6EE7B7", "#059669", "#09634B"
        std_bg, std_fg, std_bd, std_hover = "#451A03", "#FCD34D", "#B45309", "#5C2607"
        neutral_bg, neutral_fg, neutral_bd = pal.surface2, pal.muted, pal.border
        restored_bg, restored_fg, restored_bd = "rgba(45, 212, 191, 0.14)", "#5EEAD4", "rgba(45, 212, 191, 0.36)"
        verbatim_bg, verbatim_fg, verbatim_bd = "rgba(48, 209, 88, 0.14)", "#6EE7B7", "rgba(48, 209, 88, 0.36)"
        censored_bg, censored_fg, censored_bd = "rgba(251, 191, 36, 0.14)", "#FCD34D", "rgba(251, 191, 36, 0.36)"
        line_bg, line_fg, line_bd = pal.surface2, pal.text, pal.border
        setting_desc_fg = pal.text_tertiary if preset == "nord" else pal.muted
        disabled_bg = pal.chrome
        disabled_fg = pal.text_tertiary
        popup_bg = pal.surface2
    else:
        hi_res_bg, hi_res_fg, hi_res_bd, hi_res_hover = "#DCFCE7", "#166534", "#86EFAC", "#BBF7D0"
        std_bg, std_fg, std_bd, std_hover = "#FEF3C7", "#92400E", "#FCD34D", "#FDE68A"
        neutral_bg, neutral_fg, neutral_bd = pal.surface2, pal.muted, pal.border
        restored_bg, restored_fg, restored_bd = "#CCFBF1", "#115E59", "#5EEAD4"
        verbatim_bg, verbatim_fg, verbatim_bd = "#DCFCE7", "#166534", "#86EFAC"
        censored_bg, censored_fg, censored_bd = "#FEF3C7", "#92400E", "#FCD34D"
        line_bg, line_fg, line_bd = pal.surface2, pal.text, pal.border
        setting_desc_fg = pal.muted
        disabled_bg = pal.surface2
        disabled_fg = pal.text_tertiary
        popup_bg = pal.card

    r_sm = pal.radius_sm
    r_md = pal.radius_md
    r_lg = pal.radius_lg
    chevron_down = _qss_icon_url("chevron_down", pal.muted)
    chevron_up = _qss_icon_url("chevron_up", pal.muted)
    chevron_down_dis = _qss_icon_url("chevron_down", pal.text_tertiary)
    chevron_up_dis = _qss_icon_url("chevron_up", pal.text_tertiary)

    return f"""
QWidget {{
    background-color: {pal.bg};
    color: {pal.text};
    font-size: {fs}px;
}}
QDialog {{
    background-color: {pal.bg};
    color: {pal.text};
}}
QStackedWidget#ToolbarStack, QWidget#ToolbarPage, QWidget#TransparentWrap {{
    background-color: transparent;
}}

/* --- Apple HIG 4px-Grid Unified Chrome --- */
QFrame#NavSidebar {{
    background-color: {pal.chrome};
    border-right: 1px solid {pal.hairline};
}}
QPushButton#NavBtn {{
    background-color: transparent;
    color: {pal.text};
    border: 1px solid transparent;
    border-radius: {r_md}px;
    padding: 0px;
    min-height: 38px;
    max-height: 38px;
    text-align: left;
}}
QPushButton#NavBtn[collapsed="true"] {{
    min-height: 60px;
    max-height: 60px;
    text-align: center;
}}
QLabel#AppBrandTitle {{
    background-color: transparent;
    color: {pal.text};
    font-size: 16px;
    font-weight: 600;
}}
QWidget#BrandOverlay {{
    background-color: transparent;
}}
QPushButton#NavBtn:hover {{
    background-color: {pal.nav_hover};
}}
QPushButton#NavBtn:checked {{
    background-color: {pal.nav_selected};
}}
QLabel#NavTitle {{
    background-color: transparent;
    color: {pal.text};
    font-weight: 500;
}}
QLabel#NavTitle[collapsed="true"] {{
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#NavBtn QLabel#NavBadge, QPushButton#NavBtn:checked QLabel#NavBadge {{
    border-radius: {r_md}px;
    padding: 0px 8px;
    font-size: 12px;
    font-weight: 600;
}}
QFrame#FilterPillBar {{
    background-color: {pal.bg};
    border-bottom: 1px solid {pal.hairline};
}}
QFrame#SearchModeCapsuleBar, QFrame#QueueStageBar {{
    background-color: {pal.bg};
    border-bottom: 1px solid {pal.hairline};
}}
QPushButton#FilterPill, QPushButton#ModePillBtn {{
    background-color: transparent;
    color: {pal.muted};
    border: 1px solid transparent;
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 24px;
    max-height: 24px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#FilterPill {{
    padding: 0px 6px;
    min-height: 26px;
    max-height: 26px;
}}
QPushButton#FilterPill:hover, QPushButton#ModePillBtn:hover {{
    background-color: {pal.nav_hover};
    color: {pal.text};
}}
QPushButton#ModeImportBtn {{
    background-color: {pal.card};
    color: {pal.muted};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 24px;
    max-height: 24px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModeImportBtn:hover {{
    background-color: {pal.hover};
    color: {pal.text};
}}
QFrame#EmptyStatePane {{
    background-color: {pal.bg};
    border: none;
}}
QLabel#LocalFileBadge {{
    background-color: {pal.surface2};
    border: 1px solid {pal.hairline};
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 30px;
    max-height: 30px;
    color: {pal.text};
    font-size: 12px;
}}
QFrame#TopToolbar {{
    background-color: {pal.chrome};
    border-bottom: 1px solid {pal.hairline};
}}
QFrame#ToolbarSep {{
    background-color: {pal.border};
    max-width: 1px;
    min-width: 1px;
    margin-top: 4px;
    margin-bottom: 4px;
}}
QFrame#ToolbarSearchBox {{
    background-color: {pal.card};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
}}
QPushButton#SearchBoxIconBtn {{
    background-color: transparent;
    border: none;
    border-radius: {r_sm}px;
    padding: 0px;
    min-height: 20px;
    max-height: 20px;
}}
QLineEdit#SearchBoxInput {{
    background-color: transparent;
    border: none;
    padding: 0px;
    min-height: 24px;
    max-height: 28px;
    color: {pal.text};
}}
QLabel#KeycapHint {{
    background-color: transparent;
    color: {pal.text_tertiary};
    border: none;
    padding: 0px 2px;
    font-size: 12px;
}}
QFrame#InspectorPane {{
    background-color: {pal.bg};
    border-left: 1px solid {pal.hairline};
}}
QFrame#InspectorDivider {{
    background-color: {pal.border};
    border: none;
    min-height: 1px;
    max-height: 1px;
}}
QLabel#InspectorSectionTitle {{
    color: {pal.text};
    font-size: {fs}px;
    font-weight: 600;
}}
QFrame#InspectorFooter, QFrame#QueueFooter {{
    background-color: {pal.chrome};
    border-top: 1px solid {pal.hairline};
}}
QFrame#StatusBar {{
    background-color: {pal.chrome};
    border-top: 1px solid {pal.hairline};
}}
QFrame#StatusSep {{
    background-color: {pal.border};
    border: none;
    min-width: 1px;
    max-width: 1px;
    min-height: 14px;
    max-height: 14px;
}}
QLabel#FooterProgressPct {{
    color: {pal.muted};
    font-size: 12px;
    font-weight: 500;
    background-color: transparent;
}}
QPushButton#StatusPillBtn {{
    background-color: transparent;
    color: {pal.muted};
    border: 1px solid transparent;
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#StatusPillBtn:hover {{
    background-color: {pal.nav_hover};
    color: {pal.text};
}}
QPushButton#StatusPillBtn:pressed {{
    background-color: {pal.nav_selected};
}}
QPushButton#StatusCancelBtn {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 12px;
}}
QPushButton#StatusCancelBtn:hover {{
    background-color: {pal.hover};
}}
QPushButton#StatusUpdateBtn {{
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#MoreTagsToggle {{
    background-color: {pal.surface2};
    color: {pal.text};
    border: 1px solid {pal.hairline};
    border-radius: {r_md}px;
    padding: 0px 10px;
    min-height: 26px;
    max-height: 26px;
    font-size: 12px;
    font-weight: 500;
    text-align: left;
}}
QPushButton#MoreTagsToggle:hover {{
    background-color: {pal.hover};
    border-color: {pal.border};
}}
QPushButton#MoreTagsToggle:checked {{
    background-color: {pal.card};
    border-color: {pal.border};
}}

/* --- Unified 32px Inputs, Combos, Spinners & Tables --- */
QLineEdit, QComboBox, QDoubleSpinBox {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 30px;
    max-height: 30px;
}}
QPlainTextEdit {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 8px;
}}
QComboBox {{
    combobox-popup: 0;
    padding: 0px 28px 0px 8px;
}}
QComboBox QLineEdit {{
    background-color: transparent;
    color: {pal.text};
    border: none;
    padding: 0px;
    min-height: 0px;
    max-height: 16777215px;
}}
QComboBox::drop-down {{
    subcontrol-origin: border;
    subcontrol-position: top right;
    width: 28px;
    border: none;
    background: transparent;
}}
QComboBox::down-arrow {{
    image: url("{chevron_down}");
    width: 12px;
    height: 12px;
}}
QComboBox::down-arrow:disabled {{
    image: url("{chevron_down_dis}");
}}
QDoubleSpinBox {{
    padding: 0px 24px 0px 8px;
}}
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    subcontrol-origin: border;
    width: 24px;
    border: none;
    background: transparent;
}}
QDoubleSpinBox::up-button {{
    subcontrol-position: top right;
    height: 16px;
}}
QDoubleSpinBox::down-button {{
    subcontrol-position: bottom right;
    height: 16px;
}}
QDoubleSpinBox::up-arrow {{
    image: url("{chevron_up}");
    width: 10px;
    height: 10px;
}}
QDoubleSpinBox::down-arrow {{
    image: url("{chevron_down}");
    width: 10px;
    height: 10px;
}}
QDoubleSpinBox::up-arrow:disabled {{
    image: url("{chevron_up_dis}");
}}
QDoubleSpinBox::down-arrow:disabled {{
    image: url("{chevron_down_dis}");
}}
QComboBox:disabled, QDoubleSpinBox:disabled, QLineEdit:disabled {{
    color: {disabled_fg};
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QFrame#ComboPopupContainer {{
    background: transparent;
    border: none;
}}
QComboBox QAbstractItemView {{
    background-color: {popup_bg};
    color: {pal.text};
    border-radius: {r_md}px;
    padding: 4px;
    outline: 0;
}}
QComboBox QAbstractItemView::item {{
    min-height: 28px;
    padding: 0px 8px;
    border-radius: {r_sm}px;
    color: {pal.text};
    background-color: transparent;
}}
QComboBox QAbstractItemView::item:hover {{
    background-color: {pal.nav_hover};
    color: {pal.text};
}}
QComboBox#CompactCombo {{
    padding: 0px 28px 0px 8px;
    min-height: 26px;
    max-height: 26px;
    border-radius: {r_md}px;
    font-size: 12px;
}}
QDoubleSpinBox#CompactSpin {{
    padding: 0px 22px 0px 8px;
    min-height: 26px;
    max-height: 26px;
    border-radius: {r_md}px;
    font-size: 12px;
}}
QDoubleSpinBox#CompactSpin::up-button, QDoubleSpinBox#CompactSpin::down-button {{
    subcontrol-origin: border;
    width: 20px;
    border: none;
    background: transparent;
}}
QDoubleSpinBox#CompactSpin::up-button {{
    subcontrol-position: top right;
    height: 14px;
    border-top-right-radius: {r_md}px;
}}
QDoubleSpinBox#CompactSpin::down-button {{
    subcontrol-position: bottom right;
    height: 14px;
    border-bottom-right-radius: {r_md}px;
}}
QDoubleSpinBox#CompactSpin::up-button:hover, QDoubleSpinBox#CompactSpin::down-button:hover {{
    background-color: {pal.nav_hover};
}}
QTableWidget {{
    background-color: {pal.bg};
    color: {pal.text};
    border: none;
    gridline-color: transparent;
    alternate-background-color: {pal.card};
    outline: 0;
}}
QTableWidget::item {{
    border-bottom: 1px solid {pal.hairline};
    padding: 4px 8px;
}}
QHeaderView::section {{
    background-color: {pal.bg};
    color: {pal.muted};
    font-size: 12px;
    font-weight: 600;
    border: none;
    border-right: 1px solid {pal.border};
    border-bottom: 1px solid {pal.border};
    padding: 8px 8px;
}}
QHeaderView::section:last {{
    border-right: none;
}}
QHeaderView::section:hover {{
    background-color: {pal.hover};
    color: {pal.text};
}}

/* --- Unified Apple Buttons & Segmented Control --- */
QPushButton {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 0px 12px;
    min-height: 30px;
    max-height: 30px;
}}
QPushButton:hover {{
    background-color: {pal.hover};
}}
QPushButton:pressed {{
    background-color: {pal.nav_selected};
}}
QPushButton:disabled {{
    color: {disabled_fg};
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QPushButton#BatchActionBtn {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 0px 10px;
    min-height: 30px;
    max-height: 30px;
    font-weight: 500;
}}
QPushButton#BatchActionBtn:hover {{
    background-color: {pal.hover};
}}
QPushButton#BatchActionBtn:pressed {{
    background-color: {pal.nav_selected};
}}
QPushButton#BatchActionBtn:disabled {{
    color: {disabled_fg};
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QPushButton#BatchActionBtn[ctaRole="soft"]:disabled {{
    color: {disabled_fg};
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QPushButton#IconToolBtn {{
    background-color: transparent;
    color: {pal.text};
    border: 1px solid transparent;
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 30px;
    max-height: 30px;
}}
QPushButton#IconToolBtn:hover {{
    background-color: {pal.nav_hover};
}}
QPushButton#IconToolBtn:pressed {{
    background-color: {pal.nav_selected};
}}
QPushButton#IconToolBtn:checked {{
    background-color: transparent;
}}
QPushButton#IconToolBtn:checked:hover {{
    background-color: {pal.nav_hover};
}}
QPushButton#IconToolBtn:disabled {{
    color: {disabled_fg};
    background-color: transparent;
    border-color: transparent;
}}
QPushButton#IconToolBtn[iconOnly="true"] {{
    padding: 0px;
}}
QPushButton#IconToolBtn[large="true"] {{
    padding: 0px;
    min-height: 34px;
    max-height: 34px;
}}
QPushButton#IconToolBtn[compact="true"] {{
    padding: 0px;
    min-height: 24px;
    max-height: 24px;
}}
QPushButton#FooterBtn {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 30px;
    max-height: 30px;
    font-size: 12px;
}}
QPushButton#FooterBtn:hover {{
    background-color: {pal.hover};
}}
QPushButton#FooterBtn:pressed {{
    background-color: {pal.nav_selected};
}}
QPushButton#FooterBtn:disabled {{
    color: {disabled_fg};
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QPushButton#InlineBtn {{
    padding: 0px 12px;
    min-height: 26px;
    max-height: 26px;
    font-size: 12px;
    border-radius: {r_md}px;
}}
QPushButton#PrimaryButton {{
    border: 1px solid transparent;
    border-radius: {r_md}px;
    padding: 0px 12px;
    min-height: 30px;
    max-height: 30px;
    font-weight: 600;
}}

/* --- Badges & Cards --- */
QLabel {{
    background-color: transparent;
}}
QLabel#MutedLabel {{
    color: {pal.muted};
    font-size: 12px;
}}
QLabel#SectionHeader {{
    color: {pal.muted};
    font-size: 12px;
    font-weight: 600;
}}
QLabel#SettingTitle {{
    color: {pal.text};
    font-size: {fs}px;
    font-weight: 600;
}}
QLabel#SettingDesc {{
    color: {setting_desc_fg};
    font-size: 12px;
    font-weight: 400;
}}
QLabel#SpeedLabel {{
    font-size: 12px;
    font-weight: 500;
}}
QLabel#SpeedLabel[idle="true"] {{
    color: {pal.muted};
    font-weight: 500;
}}
QLabel#TagDiffBanner {{
    border-radius: {r_md}px;
    padding: 4px 8px;
    font-size: 12px;
}}
QLabel#CoverPreview {{
    background-color: {pal.surface2};
    border: 1px solid {pal.hairline};
    border-radius: {r_lg}px;
    color: {pal.muted};
}}
QLabel#CoverPreview[hasCover="true"] {{
    border: none;
    background-color: transparent;
}}
QLabel#CoverSourceBadge {{
    background-color: rgba(15, 18, 26, 188);
    color: #FFFFFF;
    border: 1px solid rgba(255, 255, 255, 48);
    border-radius: 8px;
    padding: 0px 8px;
    min-height: 20px;
    max-height: 20px;
    font-size: 12px;
    font-weight: 600;
}}
QComboBox#QualityBadge {{
    border-radius: {r_md}px;
    padding: 0px 10px;
    min-height: 28px;
    max-height: 28px;
    font-weight: 600;
}}
QComboBox#QualityBadge::drop-down {{
    width: 0px;
    border: none;
}}
QComboBox#QualityBadge::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QComboBox#QualityBadge[qualityState="hi_res"],
QComboBox#QualityBadge[qualityState="hi_res"]:hover,
QComboBox#QualityBadge[qualityState="hi_res"]:focus,
QComboBox#QualityBadge[qualityState="hi_res"]:on,
QComboBox#QualityBadge[qualityState="hi_res"]:pressed {{
    background-color: {hi_res_bg};
    color: {hi_res_fg};
    border: 1px solid {hi_res_bd};
}}
QComboBox#QualityBadge[qualityState="hi_res"][hasDropdown="true"]:hover {{
    background-color: {hi_res_hover};
}}
QComboBox#QualityBadge[qualityState="standard"],
QComboBox#QualityBadge[qualityState="standard"]:hover,
QComboBox#QualityBadge[qualityState="standard"]:focus,
QComboBox#QualityBadge[qualityState="standard"]:on,
QComboBox#QualityBadge[qualityState="standard"]:pressed {{
    background-color: {std_bg};
    color: {std_fg};
    border: 1px solid {std_bd};
}}
QComboBox#QualityBadge[qualityState="standard"][hasDropdown="true"]:hover {{
    background-color: {std_hover};
}}
QComboBox#QualityBadge[qualityState="neutral"],
QComboBox#QualityBadge[qualityState="neutral"]:hover,
QComboBox#QualityBadge[qualityState="neutral"]:focus,
QComboBox#QualityBadge[qualityState="neutral"]:on,
QComboBox#QualityBadge[qualityState="neutral"]:pressed {{
    background-color: {neutral_bg};
    color: {neutral_fg};
    border: 1px solid {neutral_bd};
}}
QComboBox#QualityBadge[qualityState="neutral"][hasDropdown="true"]:hover {{
    background-color: {pal.hover};
}}
QLabel#LyricBadge {{
    border-radius: {r_md}px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 12px;
    font-weight: 500;
}}
QLabel#LyricBadge[lyricState="verbatim"] {{
    background-color: {verbatim_bg};
    color: {verbatim_fg};
    border: 1px solid {verbatim_bd};
}}
QLabel#LyricBadge[lyricState="restored"] {{
    background-color: {restored_bg};
    color: {restored_fg};
    border: 1px solid {restored_bd};
}}
QLabel#LyricBadge[lyricState="censored"] {{
    background-color: {censored_bg};
    color: {censored_fg};
    border: 1px solid {censored_bd};
}}
QLabel#LyricBadge[lyricState="line"] {{
    background-color: {line_bg};
    color: {line_fg};
    border: 1px solid {line_bd};
}}
QLabel#LyricBadge[lyricState="neutral"] {{
    background-color: {neutral_bg};
    color: {neutral_fg};
    border: 1px solid {neutral_bd};
}}
QFrame#PreviewBar {{
    background-color: {pal.surface2};
    border: 1px solid {pal.hairline};
    border-radius: {r_md}px;
}}
QLabel#PreviewTimeLabel {{
    color: {pal.muted};
    font-size: 12px;
    background-color: transparent;
}}
QPushButton#PreviewPlayBtn {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: 16px;
    padding: 0px;
    min-width: 30px;
    max-width: 32px;
    min-height: 30px;
    max-height: 32px;
}}
QPushButton#PreviewPlayBtn:hover {{
    background-color: {pal.hover};
}}
QPushButton#PreviewPlayBtn:pressed {{
    background-color: {pal.nav_selected};
}}
QPushButton#PreviewPlayBtn:disabled {{
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QPushButton#MiniPreviewPlayBtn {{
    background-color: {pal.card};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: 12px;
    padding: 0px;
    min-width: 22px;
    max-width: 24px;
    min-height: 22px;
    max-height: 24px;
}}
QPushButton#MiniPreviewPlayBtn:hover {{
    background-color: {pal.hover};
}}
QPushButton#MiniPreviewPlayBtn:pressed {{
    background-color: {pal.nav_selected};
}}
QFrame#QueueBar {{
    background-color: transparent;
    border: none;
}}
QFrame#PreviewBar QSlider {{
    background-color: transparent;
    border: none;
    min-height: 20px;
    max-height: 20px;
}}
QFrame#QueueBar QLabel {{
    background-color: transparent;
}}
QProgressBar#SlimProgress, QProgressBar#UpdateProgress {{
    border: none;
    background-color: transparent;
    min-height: 8px;
    max-height: 8px;
}}

/* --- Drag-and-Drop Overlay & Cover Lightbox --- */
QFrame#DropOverlay {{
    background-color: rgba(15, 23, 42, 0.52);
    border: none;
}}
QFrame#DropOverlayCard {{
    background-color: {pal.card};
    color: {pal.text};
    border-radius: {r_lg}px;
}}
QFrame#CoverLightboxCard {{
    background-color: {pal.card};
    border: 1px solid {pal.hairline};
    border-radius: {r_lg}px;
}}
QListView {{
    background-color: {popup_bg};
    color: {pal.text};
    border-radius: {r_md}px;
    padding: 4px;
    outline: 0;
}}
QListView::item {{
    min-height: 28px;
    padding: 0px 8px;
    border-radius: {r_sm}px;
    color: {pal.text};
    background-color: transparent;
}}
QListView::item:hover {{
    background-color: {pal.nav_hover};
    color: {pal.text};
}}
QFrame#LyricsCard {{
    background-color: {pal.card};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
}}
QFrame#LyricsCardHeader {{
    background-color: transparent;
    border: none;
    border-bottom: 1px solid {pal.hairline};
}}
QFrame#LyricsModeSegment {{
    background-color: {pal.surface2};
    border: 1px solid {pal.hairline};
    border-radius: {r_md}px;
}}
QPushButton#LyricsModeBtn {{
    background-color: transparent;
    color: {pal.muted};
    border: none;
    border-radius: {r_sm}px;
    padding: 0px 8px;
    min-height: 22px;
    max-height: 22px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#LyricsModeBtn:hover {{
    color: {pal.text};
}}
QListWidget#LyricsPreviewList {{
    background-color: transparent;
    color: {pal.text};
    border: none;
    padding: 6px 8px;
    outline: 0;
}}
QListWidget#LyricsPreviewList::item {{
    min-height: 0px;
    padding: 4px 8px;
    border-radius: {r_sm}px;
}}
QListWidget#LyricsPreviewList::item:hover {{
    background-color: {pal.nav_hover};
}}
QPlainTextEdit#LyricsRawEditor {{
    background-color: transparent;
    color: {pal.text};
    border: none;
    border-radius: 0px;
    padding: 6px 8px;
}}
QLabel#LyricsEmptyLabel {{
    background-color: transparent;
    color: {pal.muted};
    border: none;
    padding: 12px;
}}

/* --- Settings Dialog & Cards --- */
QFrame#SettingsSidebar {{
    background-color: {pal.chrome};
    border-right: 1px solid {pal.hairline};
}}
QPushButton#SettingsNavBtn {{
    background-color: transparent;
    color: {pal.text};
    border: 1px solid transparent;
    border-radius: {r_md}px;
    padding: 0px 12px;
    min-height: 34px;
    max-height: 34px;
    font-weight: 500;
    text-align: left;
}}
QPushButton#SettingsNavBtn:hover {{
    background-color: {pal.nav_hover};
}}
QPushButton#SettingsNavBtn:checked {{
    background-color: {pal.nav_selected};
}}
QFrame#SettingsGroupCard {{
    background-color: {pal.card};
    border: 1px solid {pal.hairline};
    border-radius: {r_lg}px;
}}
QFrame#SettingsGroupCard QLabel {{
    background-color: transparent;
}}
QFrame#SettingsRow {{
    background-color: transparent;
    border-bottom: 1px solid {pal.hairline};
}}
QFrame#SettingsRowLast {{
    background-color: transparent;
    border-bottom: none;
}}

/* --- ToolTip, Toast & Command Palette --- */
QToolTip {{
    background-color: {popup_bg};
    color: {pal.text};
    border: 1px solid {pal.border};
    border-radius: {r_md}px;
    padding: 5px 9px;
    font-size: {fs}px;
}}
QFrame#ToastBanner {{
    background-color: {popup_bg};
    color: {pal.text};
    border-radius: {r_md}px;
}}
QFrame#ToastAccentBar {{
    border: none;
    border-radius: {r_sm}px;
}}
QFrame#ToastAccentBar[toastLevel="success"] {{
    background-color: {pal.success};
}}
QFrame#ToastAccentBar[toastLevel="warning"] {{
    background-color: {pal.warning};
}}
QFrame#ToastAccentBar[toastLevel="error"] {{
    background-color: {pal.error};
}}
QFrame#SearchHistoryPopup {{
    background-color: {popup_bg};
    border-radius: {r_md}px;
}}
QFrame#SearchHistoryHeader {{
    background-color: transparent;
    border-bottom: 1px solid {pal.hairline};
}}
QPushButton#SearchHistoryClearBtn {{
    background-color: transparent;
    color: {pal.muted};
    border: none;
    border-radius: {r_sm}px;
    padding: 0px 4px;
    min-height: 20px;
    max-height: 20px;
    font-size: 12px;
}}
QPushButton#SearchHistoryClearBtn:hover {{
    background-color: {pal.nav_hover};
}}
QListWidget#SearchHistoryList {{
    background-color: transparent;
    border: none;
    outline: 0;
    padding: 4px;
}}
QListWidget#SearchHistoryList::item {{
    min-height: 32px;
    max-height: 32px;
    padding: 0px;
    border-radius: {r_sm}px;
    background-color: transparent;
}}
QListWidget#SearchHistoryList::item:hover {{
    background-color: {pal.nav_hover};
}}
QPushButton#HistoryRowRemoveBtn {{
    background-color: transparent;
    border: none;
    border-radius: {r_sm}px;
    padding: 0px;
    min-height: 22px;
    max-height: 22px;
}}
QPushButton#HistoryRowRemoveBtn:hover {{
    background-color: {pal.hover};
}}

/* --- Menus & Scrollbars --- */
QMenu {{
    background-color: {popup_bg};
    color: {pal.text};
    border-radius: {r_lg}px;
    padding: 4px;
}}
QMenu::item {{
    padding: 4px 12px;
    border-radius: {r_md}px;
}}
QMenu::icon {{
    padding-left: 10px;
}}
QMenu::item:disabled {{
    color: {pal.muted};
    background-color: transparent;
}}
QMenu::separator {{
    height: 1px;
    background-color: {pal.hairline};
    margin: 4px 8px;
}}
QScrollArea {{
    border: none;
    background-color: transparent;
}}
QAbstractScrollArea::corner {{
    background: transparent;
    border: none;
}}
QWidget#qt_scrollarea_vcontainer,
QWidget#qt_scrollarea_hcontainer {{
    background-color: transparent;
    border: none;
}}
QFrame#LyricsCard QWidget#qt_scrollarea_vcontainer,
QFrame#LyricsCard QWidget#qt_scrollarea_hcontainer,
QPlainTextEdit QWidget#qt_scrollarea_vcontainer,
QPlainTextEdit QWidget#qt_scrollarea_hcontainer {{
    background-color: {pal.card};
}}
QComboBox QAbstractItemView QWidget#qt_scrollarea_vcontainer,
QComboBox QAbstractItemView QWidget#qt_scrollarea_hcontainer,
QListWidget#SearchHistoryList QWidget#qt_scrollarea_vcontainer,
QListWidget#SearchHistoryList QWidget#qt_scrollarea_hcontainer {{
    background-color: {popup_bg};
}}
QTableWidget QWidget#qt_scrollarea_vcontainer,
QTableWidget QWidget#qt_scrollarea_hcontainer,
QScrollArea QWidget#qt_scrollarea_vcontainer,
QScrollArea QWidget#qt_scrollarea_hcontainer {{
    background-color: {pal.bg};
}}
QScrollBar:vertical {{
    background-color: transparent;
    border: none;
    width: 10px;
    margin: 4px 1px 4px 1px;
}}
QFrame#LyricsCard QScrollBar:vertical,
QFrame#LyricsCard QScrollBar:horizontal,
QPlainTextEdit QScrollBar:vertical,
QPlainTextEdit QScrollBar:horizontal {{
    background-color: {pal.card};
}}
QComboBox QAbstractItemView QScrollBar:vertical,
QComboBox QAbstractItemView QScrollBar:horizontal,
QListWidget#SearchHistoryList QScrollBar:vertical,
QListWidget#SearchHistoryList QScrollBar:horizontal {{
    background-color: {popup_bg};
}}
QTableWidget QScrollBar:vertical,
QTableWidget QScrollBar:horizontal,
QScrollArea QScrollBar:vertical,
QScrollArea QScrollBar:horizontal {{
    background-color: {pal.bg};
}}
QScrollBar::handle:vertical {{
    background: {pal.border};
    border: none;
    border-radius: {r_sm}px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{
    background: {pal.muted};
}}
QScrollBar::handle:vertical:pressed {{
    background: {pal.text_tertiary};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    border: none;
    background: none;
    height: 0px;
    width: 0px;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    border: none;
}}
QScrollBar:horizontal {{
    background: transparent;
    border: none;
    height: 10px;
    margin: 1px 4px 1px 4px;
}}
QScrollBar::handle:horizontal {{
    background: {pal.border};
    border: none;
    border-radius: {r_sm}px;
    min-width: 28px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {pal.muted};
}}
QScrollBar::handle:horizontal:pressed {{
    background: {pal.text_tertiary};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    border: none;
    background: none;
    width: 0px;
    height: 0px;
}}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    border: none;
}}
QCheckBox {{
    background-color: transparent;
    color: {pal.text};
    spacing: 8px;
    min-height: 22px;
    padding: 2px 0px;
}}
QCheckBox::indicator, QTableWidget::indicator {{
    width: 14px;
    height: 14px;
    border-radius: {r_sm}px;
    border: 1px solid {pal.border};
    background-color: {pal.card};
}}
QCheckBox::indicator:disabled, QTableWidget::indicator:disabled {{
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QRadioButton {{
    background-color: transparent;
    color: {pal.text};
    spacing: 8px;
    min-height: 22px;
    padding: 2px 0px;
}}
QRadioButton::indicator {{
    width: 14px;
    height: 14px;
    border-radius: 8px;
    border: 1px solid {pal.border};
    background-color: {pal.card};
}}
QRadioButton::indicator:disabled {{
    background-color: {disabled_bg};
    border-color: {pal.hairline};
}}
QSplitter::handle {{
    background-color: {pal.hairline};
    width: 1px;
}}
"""


def build_accent_qss(
    *,
    is_dark: bool,
    accent_hex: str | None = None,
    preset: str = "default",
) -> str:
    """Build the complete dynamic accent stylesheet layer so every control matches the active accent."""
    pal = resolve_theme_palette(is_dark=is_dark, preset=preset, accent_hex=accent_hex)
    accent = pal.accent
    accent_fg = accent_fg_hex(accent)
    accent_hover = _darken_hex(accent, 0.88)
    accent_pressed = _darken_hex(accent, 0.78)
    accent_disabled = _tint_rgba(accent, 0.45)
    accent_tint = _tint_rgba(accent, 0.14 if pal.is_dark else 0.09)
    row_sel = _tint_rgba(accent, 0.24 if pal.is_dark else 0.14)
    row_sel_inactive = _tint_rgba(accent, 0.18 if pal.is_dark else 0.10)
    row_sel_fg = pal.text
    if pal.is_dark:
        diff_bg, diff_fg, diff_bd = _tint_rgba(accent, 0.14), pal.text, _tint_rgba(accent, 0.40)
        popup_border = accent
    else:
        diff_bg, diff_fg, diff_bd = _tint_rgba(accent, 0.08), pal.text, _tint_rgba(accent, 0.28)
        popup_border = pal.border
    check_url = _qss_icon_url("check", accent_fg)
    radio_dot_url = _qss_icon_url("radio_dot", accent_fg)

    return f"""
QLabel#NavTitle[active="true"] {{ color: {accent}; }}
QPushButton#NavBtn QLabel#NavBadge, QPushButton#NavBtn:checked QLabel#NavBadge {{ background-color: {accent_tint}; color: {accent}; }}
QPushButton#FilterPill:checked, QPushButton#ModePillBtn:checked, QPushButton#LyricsModeBtn:checked {{ background-color: {accent_tint}; color: {accent}; font-weight: 600; }}
QFrame#ToolbarSearchBox[focused="true"], QFrame#LyricsCard[focused="true"] {{ border-color: {accent}; }}
QPushButton#StatusPillBtn[active="true"], QPushButton#StatusPillBtn[active="true"]:hover {{ background-color: {accent_tint}; color: {accent}; }}
QPushButton#StatusUpdateBtn {{ background-color: {accent_tint}; color: {accent}; border: 1px solid {accent}; }}
QPushButton#StatusUpdateBtn:hover {{ background-color: {accent}; color: {accent_fg}; }}
QPushButton#MoreTagsToggle:checked {{ color: {accent}; }}
QLineEdit, QComboBox, QDoubleSpinBox, QPlainTextEdit, QComboBox QLineEdit {{ selection-background-color: {accent}; selection-color: {accent_fg}; }}
QLineEdit[fieldChanged="true"] {{ background-color: {accent_tint}; border-color: {accent}; }}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QDoubleSpinBox:focus {{ border-color: {accent}; }}
QComboBox QAbstractItemView {{ border: 1px solid {popup_border}; selection-background-color: {accent}; selection-color: {accent_fg}; }}
QComboBox QAbstractItemView::item:selected, QComboBox QAbstractItemView::item:selected:active, QComboBox QAbstractItemView::item:selected:!active {{ background-color: {accent}; color: {accent_fg}; }}
QTableWidget {{ selection-background-color: {row_sel}; selection-color: {row_sel_fg}; }}
QTableWidget::item:selected, QTableWidget::item:selected:active {{ background-color: {row_sel}; color: {row_sel_fg}; }}
QTableWidget::item:selected:!active {{ background-color: {row_sel_inactive}; color: {row_sel_fg}; }}
QPushButton#BatchActionBtn[ctaRole="primary"] {{ background-color: {accent}; color: {accent_fg}; border: 1px solid transparent; font-weight: 600; }}
QPushButton#BatchActionBtn[ctaRole="primary"]:hover {{ background-color: {accent_hover}; }}
QPushButton#BatchActionBtn[ctaRole="primary"]:pressed {{ background-color: {accent_pressed}; }}
QPushButton#BatchActionBtn[ctaRole="primary"]:disabled {{ background-color: {accent_disabled}; color: {accent_fg}; border-color: transparent; }}
QPushButton#BatchActionBtn[ctaRole="soft"] {{ background-color: {accent_tint}; color: {accent}; border: 1px solid {accent}; font-weight: 600; }}
QPushButton#BatchActionBtn[ctaRole="soft"]:hover {{ background-color: {accent}; color: {accent_fg}; }}
QPushButton#PrimaryButton {{ background-color: {accent}; color: {accent_fg}; }}
QPushButton#PrimaryButton:hover {{ background-color: {accent_hover}; }}
QPushButton#PrimaryButton:pressed {{ background-color: {accent_pressed}; }}
QPushButton#PrimaryButton:disabled {{ background-color: {accent_disabled}; color: {accent_fg}; }}
QLabel#SpeedLabel[idle="false"] {{ color: {accent}; }}
QLabel#TagDiffBanner {{ background-color: {diff_bg}; color: {diff_fg}; border: 1px solid {diff_bd}; }}
QPushButton#PreviewPlayBtn:hover, QPushButton#MiniPreviewPlayBtn:hover {{ border-color: {accent}; }}
QFrame#DropOverlayCard {{ border: 2px dashed {accent}; }}
QListView {{ border: 1px solid {popup_border}; selection-background-color: {accent}; selection-color: {accent_fg}; }}
QListView::item:selected, QListView::item:selected:active, QListView::item:selected:!active {{ background-color: {accent}; color: {accent_fg}; }}
QListWidget#LyricsPreviewList, QListWidget#SearchHistoryList {{ border: none; background-color: transparent; border-radius: 0px; }}
QPushButton#SettingsNavBtn:checked {{ color: {accent}; }}
QToolTip, QFrame#ToastBanner, QMenu {{ border: 1px solid {popup_border}; }}
QFrame#SearchHistoryPopup {{ border: 1px solid {pal.border}; }}
QFrame#ToastAccentBar {{ background-color: {accent}; }}
QPushButton#SearchHistoryClearBtn:hover {{ color: {accent}; }}
QListWidget#SearchHistoryList::item:selected {{ background-color: {row_sel}; }}
QMenu::item:selected {{ background-color: {accent}; color: {accent_fg}; }}
QCheckBox::indicator:hover, QTableWidget::indicator:hover, QRadioButton::indicator:hover {{ border-color: {accent}; }}
QCheckBox::indicator:checked, QTableWidget::indicator:checked {{ background-color: {accent}; border: 1px solid {accent}; image: url("{check_url}"); }}
QRadioButton::indicator:checked {{ background-color: {accent}; border: 1px solid {accent}; image: url("{radio_dot_url}"); }}
"""


def build_app_qss(
    *,
    is_dark: bool,
    accent_hex: str | None = None,
    preset: str = "default",
    base_font_px: int = 12,
) -> str:
    """Build cohesive Apple-inspired Qt stylesheet for the selected theme, preset, and font scale."""
    static_qss = build_static_base_qss(is_dark=is_dark, preset=preset, base_font_px=base_font_px)
    accent_qss = build_accent_qss(is_dark=is_dark, accent_hex=accent_hex, preset=preset)
    return f"{static_qss}\n{accent_qss}"
