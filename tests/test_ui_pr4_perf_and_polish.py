"""Offscreen PySide6 tests for PR 4: QSS accent decoupling, dual-mode lyrics, badges, and HiDPI cover rendering."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.models import AudioQualityInfo
from music_toolbox.ui.dpi_utils import effective_dpr, render_hidpi_cover_pixmap
from music_toolbox.ui.lyrics_preview import DualModeLyricsView, parse_clean_lyric_lines
from music_toolbox.ui.theme_accent import (
    build_accent_overlay_qss,
    compose_fast_theme_qss,
    format_audio_badge_text,
    format_cover_badge_text,
    get_static_base_qss,
)


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_qss_static_base_cached_and_dynamic_accent_overlay() -> None:
    _get_app()
    get_static_base_qss.cache_clear()
    base = get_static_base_qss(is_dark=True, preset="default", base_font_px=14)
    q1 = compose_fast_theme_qss(is_dark=True, accent_hex="#8B5CF6", preset="default", base_font_px=14)
    q2 = compose_fast_theme_qss(is_dark=True, accent_hex="#EF4444", preset="default", base_font_px=14)
    assert get_static_base_qss.cache_info().hits >= 2
    assert "#8B5CF6" in q1 and "#EF4444" in q2
    assert "#8B5CF6" not in q2
    assert "#0A84FF" not in q2
    overlay = build_accent_overlay_qss(accent_hex="#10B981", is_dark=False)
    assert len(overlay) < len(base) // 3
    assert "#10B981" in overlay
    for selector in (
        'QLabel#NavTitle[active="true"]',
        "QPushButton#PrimaryButton:disabled",
        "QCheckBox::indicator:checked",
        "QTableWidget::item:selected",
        "QPushButton#ModePillBtn:checked",
    ):
        assert selector in overlay


def test_compact_cover_and_audio_badges() -> None:
    assert format_cover_badge_text(3000, 3000, is_original=True) == "原圖 3000×3000"
    assert format_cover_badge_text(2048, 2048, transcoded=True) == "轉檔 2048×2048"
    assert format_audio_badge_text(AudioQualityInfo(is_flac=True, bits_per_sample=24, sample_rate_hz=48000)) == "真 24-bit"
    assert format_audio_badge_text(AudioQualityInfo(is_flac=True, bits_per_sample=16, sample_rate_hz=44100)) == "FLAC"
    assert format_audio_badge_text(AudioQualityInfo(is_flac=False, reported_br=320)) == "320K"


def test_dual_mode_lyrics_preview_sync_and_lossless_toggle() -> None:
    _get_app()
    sample_lrc = (
        "[ti:群青]\n"
        "[00:01.000]<00:01.000>嗚呼<00:01.800>いつもの\n"
        "[00:04.500]<00:04.500>朝が<00:05.200>来る\n"
    )
    parsed = parse_clean_lyric_lines(sample_lrc)
    assert len(parsed) == 2
    assert parsed[0][1] == "嗚呼いつもの"
    assert parsed[1][1] == "朝が来る"

    view = DualModeLyricsView()
    view.set_lyrics(sample_lrc)
    assert view.view_mode == "preview"
    assert view.preview_list.count() == 2
    assert view.preview_list.item(0).text() == "嗚呼いつもの"

    assert view.set_playback_position(1.5) == 0
    assert view.set_playback_position(5.0) == 1

    view.set_view_mode("edit")
    assert view.view_mode == "edit"
    assert "<00:01.000>嗚呼" in view.raw_lyrics()
    view.set_view_mode("preview")
    assert view.preview_list.count() == 2
    view.close()


def test_hidpi_cover_pixmap_scales_to_125_and_150_dpr() -> None:
    _get_app()
    assert 1.0 <= effective_dpr() <= 4.0
    raw_jpg = make_solid_image_bytes(300, 300, (50, 120, 210), fmt="JPEG")

    pm_125 = render_hidpi_cover_pixmap(raw_jpg, logical_size=120, dpr=1.25)
    assert not pm_125.isNull()
    assert pm_125.width() == 150
    assert pm_125.devicePixelRatio() == 1.25

    pm_150 = render_hidpi_cover_pixmap(raw_jpg, logical_size=120, dpr=1.5)
    assert not pm_150.isNull()
    assert pm_150.width() == 180
    assert pm_150.devicePixelRatio() == 1.5
