"""Offscreen PySide6 GUI smoke tests for MainWindow and SettingsDialog."""

from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from music_toolbox.image_ops import make_solid_image_bytes
from music_toolbox.lyrics_service import format_lddc_lyrics_orig_only
from music_toolbox.models import AppSettings, AudioQualityInfo, CoverArt, GDTrack, LyricResult, LyricsStyle, TrackBundle
from music_toolbox.ui.main_window import MainWindow
from music_toolbox.ui.settings_dialog import SettingsDialog
from music_toolbox.ui.theme import build_app_qss
from LDDC.common.models import Artist, LyricInfo, Lyrics, LyricsData, LyricsLine, LyricsType, LyricsWord, SongInfo, Source


def _get_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        app.setStyleSheet(build_app_qss(is_dark=False))
    return app


def _dummy_cover() -> CoverArt:
    data = make_solid_image_bytes(500, 500, (32, 96, 192), fmt="JPEG")
    return CoverArt(data=data, mime="image/jpeg", width=500, height=500)


def test_main_window_and_settings_smoke(tmp_path: Path, monkeypatch) -> None:
    app = _get_app()
    assert AppSettings().lyrics_style == LyricsStyle.LINE_LRC
    settings = AppSettings(output_dir=str(tmp_path / "out"), lyrics_style=LyricsStyle.ENHANCED_LRC)
    win = MainWindow(settings=settings, settings_path=tmp_path / "settings.json")
    win.show()
    app.processEvents()

    # Mode switching (GD / Local / Batch)
    win.set_mode("batch")
    assert win.mode_stack.currentIndex() == 2
    assert win.left_table_stack.currentIndex() == 1
    assert "批次" in win.export_btn.text()

    win.set_mode("local")
    assert win.mode_stack.currentIndex() == 1
    assert win.left_table_stack.currentIndex() == 0
    assert win.export_btn.text() == "輸出檔案"

    win.set_mode("gd")
    assert win.mode_stack.currentIndex() == 0
    assert win.left_table_stack.currentIndex() == 0
    assert win.export_btn.text() == "下載輸出"

    # Populate candidates and track bundle preview
    t1 = GDTrack(
        id="1472480890",
        name="群青",
        artists=["YOASOBI"],
        album="群青",
        pic_id="109951165251958014",
        lyric_id="1472480890",
        source="netease",
        audio_url="https://example.invalid/1.flac",
        quality=AudioQualityInfo(
            is_flac=True,
            bits_per_sample=24,
            sample_rate_hz=48000,
            channels=2,
            duration_sec=248.44,
            total_bytes=58_089_541,
            reported_br=1870,
            extension=".flac",
        ),
    )
    t2 = GDTrack(
        id="Lw0Q",
        name="群青",
        artists=["YOASOBI"],
        album="羣青",
        pic_id="4792",
        lyric_id="Lw0Q",
        source="joox",
        is_variant_penalized=False,
    )
    win.populate_candidates([t1, t2])
    assert win.candidate_table.rowCount() == 2

    sinfo = SongInfo(source=Source.KG, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    raw_lyr = Lyrics(LyricInfo(source=Source.KG, songinfo=sinfo))
    raw_lyr["orig"] = LyricsData(
        [LyricsLine(1000, 3000, [LyricsWord(1000, 1800, "嗚呼"), LyricsWord(1800, 3000, "いつもの")])]
    )
    raw_lyr.types["orig"] = LyricsType.VERBATIM

    lyr = LyricResult(
        text=format_lddc_lyrics_orig_only(raw_lyr, LyricsStyle.ENHANCED_LRC, title="群青", artist="YOASOBI"),
        source_label="LDDC · 酷狗（逐字原文 · 已還原*）",
        is_verbatim=True,
        raw_source="KG",
        match_score=100.0,
        track_summary="YOASOBI - 群青",
        censor_count=0,
        uncensored_from="LRCLIB",
        short_source="酷狗",
        raw_lyrics=raw_lyr,
    )
    lyr_line = LyricResult(
        text="[00:01.000]嗚呼いつもの\n",
        source_label="LDDC · LRCLIB（逐行原文）",
        is_verbatim=False,
        raw_source="LRCLIB",
        match_score=95.0,
        track_summary="YOASOBI - 群青",
        short_source="LRCLIB",
    )
    bundle = TrackBundle(
        selected_track=t1,
        probed_counterparts=[t1],
        cover=_dummy_cover(),
        lyrics=lyr,
        lyric_candidates=[lyr, lyr_line],
        selection_note="已確認 網易雲 最高音質（24-bit FLAC · 48 kHz · 55.4 MiB）",
    )
    win.apply_bundle_to_ui(bundle)
    app.processEvents()

    assert win.title_edit.text() == "群青"
    assert win.artist_edit.text() == "YOASOBI"
    assert "24-bit 無損" in win.quality_badge.text()
    assert win.export_btn.isEnabled() is True
    assert "<00:01.000>嗚呼" in win.lyrics_edit.toPlainText()
    assert "已還原*" in win.lyric_type_badge.text()
    assert "[逐字]" in win.lyric_combo.itemText(0)
    assert "[逐行]" in win.lyric_combo.itemText(1)

    # All 4 lyric styles present with concise labels
    assert win.lyric_style_combo.count() == 4
    for i in range(win.lyric_style_combo.count()):
        assert win.lyric_style_combo.itemText(i).strip() != ""

    # Preview bar in GD mode: Play & Copy URL enabled and visible
    assert win.preview_play_btn.isEnabled() is True
    assert win.copy_url_btn.isVisible() is True
    assert win.copy_url_btn.isEnabled() is True
    win.copy_url_btn.click()
    assert app.clipboard().text() == "https://example.invalid/1.flac"

    # Inline style switch reformats instantly without network
    line_idx = win.lyric_style_combo.findData(LyricsStyle.LINE_LRC)
    win.lyric_style_combo.setCurrentIndex(line_idx)
    app.processEvents()
    assert "<00:01.000>" not in win.lyrics_edit.toPlainText()
    assert "[00:01.000]嗚呼いつもの" in win.lyrics_edit.toPlainText()

    # Plain-text mode removes timestamps and metadata headers cleanly, and restores on switch back
    plain_idx = win.lyric_style_combo.findData(LyricsStyle.PLAIN_TEXT)
    win.lyric_style_combo.setCurrentIndex(plain_idx)
    app.processEvents()
    assert win.lyrics_edit.toPlainText().strip() == "嗚呼いつもの"
    assert "[" not in win.lyrics_edit.toPlainText() and "<" not in win.lyrics_edit.toPlainText()

    enh_idx = win.lyric_style_combo.findData(LyricsStyle.ENHANCED_LRC)
    win.lyric_style_combo.setCurrentIndex(enh_idx)
    app.processEvents()
    assert "<00:01.000>嗚呼" in win.lyrics_edit.toPlainText()

    # Text-only candidate also toggles PLAIN_TEXT <-> LINE_LRC losslessly via raw_text
    win.lyric_combo.setCurrentIndex(1)
    win.lyric_style_combo.setCurrentIndex(plain_idx)
    app.processEvents()
    assert win.lyrics_edit.toPlainText().strip() == "嗚呼いつもの"
    win.lyric_style_combo.setCurrentIndex(line_idx)
    app.processEvents()
    assert "[00:01.000]嗚呼いつもの" in win.lyrics_edit.toPlainText()

    # GD queue add / clear smoke + multi-track queue bar visibility
    assert win.gd_queue_bar.isHidden() is False
    assert win.queue_add_btn.isEnabled() is True
    win._add_selected_to_gd_queue([0, 1])
    assert len(win._gd_queue) == 2
    assert "2 首" in win.queue_status_label.text()
    win._clear_gd_queue()
    assert len(win._gd_queue) == 0

    # Lyric time-offset spinbox adjustment, manual input, reset, & live sync line highlight
    win.lyric_combo.setCurrentIndex(0)
    win.lyric_style_combo.setCurrentIndex(enh_idx)
    app.processEvents()
    assert win.lyric_offset_spin.text() == "+0 秒"
    win.lyric_offset_spin.stepUp()
    app.processEvents()
    assert win.lyric_offset_spin.text() == "+0.1 秒"
    assert "<00:01.100>嗚呼" in win.lyrics_edit.toPlainText()
    win.lyric_offset_spin.setValue(0.5)
    app.processEvents()
    assert win.lyric_offset_spin.text() == "+0.5 秒"
    assert "<00:01.500>嗚呼" in win.lyrics_edit.toPlainText()
    assert win.lyric_offset_spin.valueFromText("+1.5 秒") == 1.5
    assert win.lyric_offset_spin.valueFromText("-0.4s") == -0.4
    win.lyric_offset_spin.setValue(0.0)
    app.processEvents()
    assert win.lyric_offset_spin.text() == "+0 秒"
    assert "<00:01.000>嗚呼" in win.lyrics_edit.toPlainText()

    # Live sync lyric highlight in edit & preview modes
    win.lyrics_view.set_view_mode("edit")
    monkeypatch.setattr(win.audio_player, "_state", "playing")
    win._on_preview_position_changed(1.2, 248.0)
    assert win._last_highlighted_line is not None
    assert len(win.lyrics_edit.extraSelections()) == 1
    win._on_preview_state_changed("stopped")
    assert win._last_highlighted_line is None
    assert win.lyrics_edit.extraSelections() == []
    win.lyrics_view.set_view_mode("preview")

    # Theme switching + adaptive cover accent extraction
    from music_toolbox.ui.theme import extract_cover_accent

    blue_bytes = make_solid_image_bytes(64, 64, (30, 100, 220), fmt="JPEG")
    red_bytes = make_solid_image_bytes(64, 64, (215, 45, 50), fmt="JPEG")
    assert extract_cover_accent(blue_bytes, is_dark=False) != extract_cover_accent(red_bytes, is_dark=True)

    win.apply_theme_settings(theme_mode="light", theme_preset="default")
    assert win.settings.theme_mode == "light"
    win.apply_theme_settings(theme_mode="dark", theme_preset="default")
    assert win.settings.theme_mode == "dark"
    assert win._is_dark is True
    win.apply_theme_settings(theme_mode="system", theme_preset="default")

    # Local mode preview + Before/After tag diff banner
    monkeypatch.setattr(win.pipeline, "search_gd", lambda *a, **kw: [])
    dummy_local = tmp_path / "YOASOBI - 群青.flac"
    dummy_local.write_bytes(b"fLaC")
    win.load_local_file(dummy_local)
    local_bundle = TrackBundle(
        selected_track=t1,
        local_audio_path=dummy_local,
        local_quality=t1.quality,
        cover=_dummy_cover(),
        lyrics=lyr,
        lyric_candidates=[lyr],
        selection_note="本地補全",
        original_meta={"title": "", "artist": "YOASOBI", "album": "", "has_cover": "", "has_lyrics": ""},
    )
    win.apply_bundle_to_ui(local_bundle)
    app.processEvents()
    assert win.preview_play_btn.isEnabled() is True
    assert win.copy_url_btn.isVisible() is False
    assert win.tag_diff_label.isHidden() is False
    assert "群青" in win.tag_diff_label.text()
    assert "+封面" in win.tag_diff_label.text()

    # Batch folder load + retry-failed button smoke
    batch_dir = tmp_path / "MyBatch"
    batch_dir.mkdir()
    (batch_dir / "YOASOBI - 群青.flac").write_bytes(b"fLaC")
    win.load_batch_folder(batch_dir)
    app.processEvents()
    assert win._mode == "batch"
    assert win.batch_table.rowCount() == 1
    assert win.export_btn.isEnabled() is True
    assert win.copy_url_btn.isVisible() is False
    assert win.gd_queue_bar.isHidden() is True
    assert win.batch_retry_failed_btn.isEnabled() is False
    win._batch_items[0].error = "暫時失敗"
    win._batch_items[0].status = "失敗：暫時失敗"
    win._update_batch_counts()
    assert win.batch_retry_failed_btn.isEnabled() is True

    # Settings dialog + persistence for PLAIN_TEXT + theme_mode + adaptive_accent
    from music_toolbox.config import load_settings, save_settings

    dlg = SettingsDialog(settings, parent=win)
    assert dlg.lyrics_style_combo.count() == 4
    for i in range(dlg.lyrics_style_combo.count()):
        assert dlg.lyrics_style_combo.itemText(i).strip() != ""
    dlg_plain_idx = dlg.lyrics_style_combo.findData(LyricsStyle.PLAIN_TEXT)
    dlg.lyrics_style_combo.setCurrentIndex(dlg_plain_idx)
    app.processEvents()
    assert dlg.ms_digits_combo.isEnabled() is False

    dlg.strict_24bit_cb.setChecked(True)
    dlg.preserve_cover_cb.setChecked(True)
    dlg.theme_combo.setCurrentIndex(dlg.theme_combo.findData("dark"))
    dlg.adaptive_accent_cb.setChecked(False)
    updated = dlg.result_settings()
    assert updated.strict_24bit_only is True
    assert updated.preserve_original_cover is True
    assert updated.lyrics_style == LyricsStyle.PLAIN_TEXT
    assert updated.theme_mode == "dark"
    assert updated.adaptive_accent is False

    cfg_path = tmp_path / "persisted_settings.json"
    save_settings(updated, path=cfg_path)
    reloaded = load_settings(path=cfg_path)
    assert reloaded.lyrics_style == LyricsStyle.PLAIN_TEXT
    assert reloaded.theme_mode == "dark"
    assert reloaded.adaptive_accent is False

    shot_path = os.environ.get("MTB_SCREENSHOT_PATH")
    if shot_path:
        win.grab().save(shot_path)

    win.close()
