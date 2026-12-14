"""Tests for LDDC verbatim original-only lyrics formatting and fallback precedence."""

from __future__ import annotations

from pathlib import Path

from LDDC.common.models import Artist, LyricInfo, Lyrics, LyricsData, LyricsLine, LyricsType, LyricsWord, SongInfo, Source

from music_toolbox import lyrics_service
from music_toolbox.lyrics_service import (
    align_lrclib_to_verbatim,
    count_censored_tokens,
    fetch_best_lyrics,
    find_active_lyric_line_from_index,
    format_lddc_lyrics_orig_only,
    parse_lyric_timestamps,
    reformat_lyric_result,
    shift_lddc_lyrics,
    shift_lrc_timestamps,
    strip_lrc_timestamps,
    uncensor_lddc_lyrics,
)
from music_toolbox.models import LyricsStyle


def _make_lddc_lyrics(
    *,
    source: Source,
    title: str,
    artist: str,
    verbatim: bool,
    with_translation: bool = True,
) -> Lyrics:
    sinfo = SongInfo(source=source, title=title, artist=Artist([artist]), album=title, duration=248000)
    linfo = LyricInfo(source=source, songinfo=sinfo)
    lyr = Lyrics(linfo)
    if verbatim:
        lyr["orig"] = LyricsData(
            [
                LyricsLine(
                    1000,
                    3000,
                    [LyricsWord(1000, 1800, "嗚呼"), LyricsWord(1800, 3000, "いつもの")],
                )
            ]
        )
        lyr.types["orig"] = LyricsType.VERBATIM
    else:
        lyr["orig"] = LyricsData(
            [LyricsLine(1000, 3000, [LyricsWord(None, None, "嗚呼 いつもの")])]
        )
        lyr.types["orig"] = LyricsType.LINEBYLINE

    if with_translation:
        lyr["ts"] = LyricsData([LyricsLine(1000, 3000, [LyricsWord(None, None, "啊 一如既往的")])])
        lyr["roma"] = LyricsData([LyricsLine(1000, 3000, [LyricsWord(None, None, "aa itsumo no")])])
    return lyr


def test_format_lddc_lyrics_keeps_only_original_and_strips_ts_roma() -> None:
    lyr = _make_lddc_lyrics(source=Source.QM, title="群青", artist="YOASOBI", verbatim=True, with_translation=True)
    enhanced = format_lddc_lyrics_orig_only(lyr, LyricsStyle.ENHANCED_LRC, ms_digits=3, title="群青", artist="YOASOBI")
    assert "[ti:群青]" in enhanced
    assert "[00:01.000]<00:01.000>嗚呼<00:01.800>いつもの<00:03.000>" in enhanced
    assert "一如既往" not in enhanced
    assert "itsumo" not in enhanced

    assert format_lddc_lyrics_orig_only(lyr, LyricsStyle.NONE) == ""
    assert not hasattr(LyricsStyle, "VERBATIM_LRC")


def test_fetch_best_lyrics_prefers_verbatim_over_line_by_line(monkeypatch) -> None:
    qm_line = _make_lddc_lyrics(source=Source.QM, title="Starboy", artist="The Weeknd", verbatim=False)
    ne_verbatim = _make_lddc_lyrics(source=Source.NE, title="Starboy", artist="The Weeknd", verbatim=True)

    def fake_search(source: Source, keyword: str, search_type, page: int = 1):
        if source == Source.QM:
            return [qm_line.info.songinfo]
        if source == Source.NE:
            return [ne_verbatim.info.songinfo]
        return []

    def fake_get_lyrics(info: SongInfo):
        if info.source == Source.QM:
            return qm_line
        return ne_verbatim

    monkeypatch.setattr(lyrics_service, "search", fake_search)
    monkeypatch.setattr(lyrics_service, "get_lyrics", fake_get_lyrics)

    gd_called = False

    def gd_fb() -> str:
        nonlocal gd_called
        gd_called = True
        return "[00:00.00]GD fallback"

    best, all_cands = fetch_best_lyrics(
        title="Starboy (Explicit)",
        artists=["The Weeknd"],
        duration_sec=248.0,
        gd_fallback_fn=gd_fb,
    )

    assert gd_called is False
    assert best is not None
    assert best.is_verbatim is True
    assert best.raw_source == "NE"
    assert len(all_cands) == 2


def test_fetch_best_lyrics_falls_back_to_gd_only_when_all_lddc_fail(monkeypatch) -> None:
    monkeypatch.setattr(lyrics_service, "search", lambda *a, **kw: [])

    best, all_cands = fetch_best_lyrics(
        title="Obscure Track",
        artists=["Unknown"],
        gd_fallback_fn=lambda: "[00:01.00]Original GD Line",
    )

    assert best is not None
    assert best.raw_source == "GD"
    assert best.is_verbatim is False
    assert "Original GD Line" in best.text
    assert len(all_cands) == 1


def test_count_censored_tokens_and_uncensor_preserves_timestamps() -> None:
    sample = (
        "[00:31.671]<00:31.671>Main <00:32.014>***** <00:32.335>outta\n"
        "[01:06.226]<01:06.226>I'm <01:06.330>a <01:06.611>************* <01:07.096>starboy<01:07.553>\n"
        "[02:00.000]<02:00.000>then <02:00.200>f**k <02:00.400>'em\n"
        "[999:00.00]***歌詞來自第三方***\n"
    )
    assert count_censored_tokens(sample) == 3

    sinfo_kg = SongInfo(source=Source.KG, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    kg = Lyrics(LyricInfo(source=Source.KG, songinfo=sinfo_kg))
    kg["orig"] = LyricsData(
        [
            LyricsLine(
                31671,
                33271,
                [
                    LyricsWord(31671, 32014, "Main "),
                    LyricsWord(32014, 32335, "***** "),
                    LyricsWord(32335, 32912, "outta "),
                    LyricsWord(32912, 33271, "your league"),
                ],
            ),
            LyricsLine(
                66226,
                67553,
                [
                    LyricsWord(66226, 66330, "I'm "),
                    LyricsWord(66330, 66611, "a "),
                    LyricsWord(66611, 67096, "************* "),
                    LyricsWord(67096, 67553, "starboy"),
                ],
            ),
            LyricsLine(
                120000,
                121000,
                [
                    LyricsWord(120000, 120200, "then "),
                    LyricsWord(120200, 120400, "f**k "),
                    LyricsWord(120400, 121000, "'em"),
                ],
            ),
        ]
    )
    kg.types["orig"] = LyricsType.VERBATIM

    sinfo_lrc = SongInfo(source=Source.LRCLIB, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    ref = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    ref["orig"] = LyricsData(
        [
            LyricsLine(31240, 33200, [LyricsWord(None, None, "Main bitch outta your league")]),
            LyricsLine(65720, 67500, [LyricsWord(None, None, "I'm a motherfucking starboy")]),
            LyricsLine(119800, 121000, [LyricsWord(None, None, "then fuck 'em")]),
        ]
    )
    ref.types["orig"] = LyricsType.LINEBYLINE

    patched, restored = uncensor_lddc_lyrics(kg, ref)
    assert restored == 3
    rendered = format_lddc_lyrics_orig_only(patched, LyricsStyle.ENHANCED_LRC)
    assert count_censored_tokens(rendered) == 0
    assert "<00:32.014>bitch <00:32.335>" in rendered
    assert "<01:06.611>motherfucking <01:07.096>" in rendered
    assert "<02:00.200>fuck <02:00.400>" in rendered


def test_fetch_best_lyrics_ranks_restored_verbatim_above_censored_and_reformats(monkeypatch) -> None:
    sinfo_kg = SongInfo(source=Source.KG, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    kg = Lyrics(LyricInfo(source=Source.KG, songinfo=sinfo_kg))
    kg["orig"] = LyricsData(
        [LyricsLine(66226, 67553, [LyricsWord(66226, 66330, "I'm "), LyricsWord(66330, 66611, "a "), LyricsWord(66611, 67096, "************* "), LyricsWord(67096, 67553, "starboy")])]
    )
    kg.types["orig"] = LyricsType.VERBATIM

    sinfo_lrc = SongInfo(source=Source.LRCLIB, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    ref = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    ref["orig"] = LyricsData([LyricsLine(65720, 67500, [LyricsWord(None, None, "I'm a motherfucking starboy")])])
    ref.types["orig"] = LyricsType.LINEBYLINE

    def fake_search(source: Source, keyword: str, search_type, page: int = 1):
        if source == Source.KG:
            return [sinfo_kg]
        if source == Source.LRCLIB:
            return [sinfo_lrc]
        return []

    def fake_get_lyrics(info: SongInfo):
        return kg if info.source == Source.KG else ref

    monkeypatch.setattr(lyrics_service, "search", fake_search)
    monkeypatch.setattr(lyrics_service, "get_lyrics", fake_get_lyrics)

    best, all_cands = fetch_best_lyrics("Starboy", ["The Weeknd"], duration_sec=230.0)
    assert best is not None
    assert best.is_verbatim is True
    assert best.censor_count == 0
    assert best.uncensored_from == "LRCLIB"
    assert "motherfucking" in best.text
    # Restored KG + cross-aligned LRCLIB verbatim + censored KG + raw LRCLIB line-by-line
    assert len(all_cands) == 4
    aligned_cands = [c for c in all_cands if c.raw_source == "LRCLIB" and c.is_verbatim]
    assert len(aligned_cands) == 1
    assert aligned_cands[0].aligned_from == "酷狗"
    assert "對齊酷狗" in aligned_cands[0].display_label()
    assert "motherfucking" in aligned_cands[0].text
    assert "<" in aligned_cands[0].text

    line_only = reformat_lyric_result(best, LyricsStyle.LINE_LRC, ms_digits=2)
    assert "[01:06.23]I'm a motherfucking starboy" in line_only
    assert "<" not in line_only


def test_uncensor_handles_char_split_netease_yrc_words() -> None:
    split_fmt = "[00:31.380]<00:31.380>then <00:32.610>f<00:32.670>*<00:32.670>*<00:32.670>k <00:32.790>'em"
    assert count_censored_tokens(split_fmt) == 1

    sinfo_ne = SongInfo(source=Source.NE, title="Without Me", artist=Artist(["Halsey"]), duration=201000)
    ne = Lyrics(LyricInfo(source=Source.NE, songinfo=sinfo_ne))
    ne["orig"] = LyricsData(
        [
            LyricsLine(
                31380,
                33750,
                [
                    LyricsWord(31380, 32280, "then "),
                    LyricsWord(32610, 32670, "f"),
                    LyricsWord(32670, 32670, "*"),
                    LyricsWord(32670, 32670, "*"),
                    LyricsWord(32670, 32670, "k "),
                    LyricsWord(32790, 32970, "'em"),
                ],
            )
        ]
    )
    ne.types["orig"] = LyricsType.VERBATIM

    sinfo_lrc = SongInfo(source=Source.LRCLIB, title="Without Me", artist=Artist(["Halsey"]), duration=201000)
    ref = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    ref["orig"] = LyricsData([LyricsLine(31360, 33700, [LyricsWord(None, None, "then fuck 'em")])])
    ref.types["orig"] = LyricsType.LINEBYLINE

    patched, restored = uncensor_lddc_lyrics(ne, ref)
    assert restored == 1
    rendered = format_lddc_lyrics_orig_only(patched, LyricsStyle.ENHANCED_LRC)
    assert count_censored_tokens(rendered) == 0
    assert "<00:32.610>f<00:32.670>u<00:32.670>c<00:32.670>k " in rendered
    assert "<00:32.790>'em" in rendered


def test_plain_text_formatting_and_strip_lrc_timestamps() -> None:
    verbatim_lyr = _make_lddc_lyrics(source=Source.QM, title="群青", artist="YOASOBI", verbatim=True, with_translation=True)
    line_lyr = _make_lddc_lyrics(source=Source.NE, title="群青", artist="YOASOBI", verbatim=False, with_translation=True)

    for lyr in (verbatim_lyr, line_lyr):
        plain = format_lddc_lyrics_orig_only(lyr, LyricsStyle.PLAIN_TEXT, title="群青", artist="YOASOBI", album="群青")
        assert "[ti:" not in plain
        assert "[ar:" not in plain
        assert "[al:" not in plain
        assert "[" not in plain
        assert "<" not in plain
        assert "一如既往" not in plain
        assert "itsumo" not in plain
        assert "嗚呼" in plain

    raw_lrc = (
        "[ti:Starboy]\n"
        "[ar:The Weeknd]\n"
        "[al:Starboy]\n\n"
        "[00:12.345]<00:12.345>Main <00:12.600>bitch\n"
        "[00:15]I'm a starboy\n"
        "[999:00.00]***歌詞來自第三方***\n"
    )
    stripped = strip_lrc_timestamps(raw_lrc)
    assert stripped == "Main bitch\nI'm a starboy\n"


def test_fetch_best_lyrics_plain_text_uncensor_and_gd_fallback_roundtrip(monkeypatch) -> None:
    sinfo_kg = SongInfo(source=Source.KG, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    kg = Lyrics(LyricInfo(source=Source.KG, songinfo=sinfo_kg))
    kg["orig"] = LyricsData(
        [
            LyricsLine(
                66226,
                67553,
                [
                    LyricsWord(66226, 66330, "I'm "),
                    LyricsWord(66330, 66611, "a "),
                    LyricsWord(66611, 67096, "************* "),
                    LyricsWord(67096, 67553, "starboy"),
                ],
            )
        ]
    )
    kg.types["orig"] = LyricsType.VERBATIM

    sinfo_lrc = SongInfo(source=Source.LRCLIB, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    ref = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    ref["orig"] = LyricsData([LyricsLine(65720, 67500, [LyricsWord(None, None, "I'm a motherfucking starboy")])])
    ref.types["orig"] = LyricsType.LINEBYLINE

    monkeypatch.setattr(
        lyrics_service,
        "search",
        lambda src, kw, st, page=1: [sinfo_kg] if src == Source.KG else ([sinfo_lrc] if src == Source.LRCLIB else []),
    )
    monkeypatch.setattr(lyrics_service, "get_lyrics", lambda info: kg if info.source == Source.KG else ref)

    best, _ = fetch_best_lyrics("Starboy", ["The Weeknd"], duration_sec=230.0, style=LyricsStyle.PLAIN_TEXT)
    assert best is not None
    assert best.censor_count == 0
    assert best.text == "I'm a motherfucking starboy\n"
    assert "[" not in best.text and "<" not in best.text

    # GD fallback test
    monkeypatch.setattr(lyrics_service, "search", lambda *a, **kw: [])
    fb, _ = fetch_best_lyrics(
        "Fallback Song",
        ["Tester"],
        style=LyricsStyle.PLAIN_TEXT,
        gd_fallback_fn=lambda: "[00:01.25]First clean line\n[999:00.00]***歌詞來自第三方***",
    )
    assert fb is not None
    assert fb.text == "First clean line\n"
    assert fb.raw_text == "[00:01.25]First clean line\n[999:00.00]***歌詞來自第三方***\n"
    restored_lrc = reformat_lyric_result(fb, LyricsStyle.LINE_LRC)
    assert "[00:01.25]First clean line" in restored_lrc


def test_shift_lrc_timestamps_shift_lddc_and_find_active_line() -> None:
    sample = (
        "[ti:群青]\n"
        "[00:00.300]<00:00.300>嗚呼<00:01.100>青\n"
        "[00:04.000]<00:04.000>過ぎる\n"
        "[999:00.00]***歌詞來自第三方***\n"
    )
    shifted_plus = shift_lrc_timestamps(sample, 500)
    assert "[ti:群青]" in shifted_plus
    assert "[00:00.800]<00:00.800>嗚呼<00:01.600>青" in shifted_plus
    assert "[00:04.500]<00:04.500>過ぎる" in shifted_plus
    assert "[999:00.00]***歌詞來自第三方***" in shifted_plus

    shifted_clamp = shift_lrc_timestamps(sample, -600)
    assert "[00:00.000]<00:00.000>嗚呼<00:00.500>青" in shifted_clamp
    assert "[00:03.400]<00:03.400>過ぎる" in shifted_clamp

    lyr = _make_lddc_lyrics(source=Source.QM, title="群青", artist="YOASOBI", verbatim=True)
    shifted_lyr = shift_lddc_lyrics(lyr, 500)
    rendered = format_lddc_lyrics_orig_only(shifted_lyr, LyricsStyle.ENHANCED_LRC)
    assert "[00:01.500]<00:01.500>嗚呼<00:02.300>いつもの<00:03.500>" in rendered

    ts_idx = parse_lyric_timestamps(sample)
    assert find_active_lyric_line_from_index(ts_idx, 0.1) is None
    assert find_active_lyric_line_from_index(ts_idx, 0.3) == 1
    assert find_active_lyric_line_from_index(ts_idx, 4.2) == 2
    assert find_active_lyric_line_from_index(parse_lyric_timestamps("嗚呼青\n過ぎる\n"), 4.2) is None


def test_align_lrclib_to_verbatim_and_none_style_skip(monkeypatch) -> None:
    # 1. English explicit LRCLIB text aligned to offset censored KG verbatim timings
    sinfo_kg = SongInfo(source=Source.KG, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    kg = Lyrics(LyricInfo(source=Source.KG, songinfo=sinfo_kg))
    kg["orig"] = LyricsData(
        [
            LyricsLine(
                31671,
                33271,
                [
                    LyricsWord(31671, 32014, "Main "),
                    LyricsWord(32014, 32335, "***** "),
                    LyricsWord(32335, 32912, "outta "),
                    LyricsWord(32912, 33271, "your league"),
                ],
            ),
            LyricsLine(
                66226,
                67553,
                [
                    LyricsWord(66226, 66330, "I'm "),
                    LyricsWord(66330, 66611, "a "),
                    LyricsWord(66611, 67096, "************* "),
                    LyricsWord(67096, 67553, "starboy"),
                ],
            ),
        ]
    )
    kg.types["orig"] = LyricsType.VERBATIM

    sinfo_lrc = SongInfo(source=Source.LRCLIB, title="Starboy", artist=Artist(["The Weeknd"]), duration=230000)
    ref = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    ref["orig"] = LyricsData(
        [
            LyricsLine(31171, 33000, [LyricsWord(None, None, "Main bitch outta your league")]),
            LyricsLine(65726, 67400, [LyricsWord(None, None, "I'm a motherfucking starboy")]),
        ]
    )
    ref.types["orig"] = LyricsType.LINEBYLINE

    aligned, matched, total = align_lrclib_to_verbatim(ref, kg)
    assert aligned is not None and (matched, total) == (2, 2)
    assert aligned.types["orig"] == LyricsType.VERBATIM
    enh = format_lddc_lyrics_orig_only(aligned, LyricsStyle.ENHANCED_LRC, ms_digits=3)
    assert "[00:31.171]<00:31.171>Main " in enh
    assert "bitch " in enh and "motherfucking " in enh
    assert count_censored_tokens(enh) == 0
    # Verify monotonic word timestamps per line
    for ln in aligned["orig"]:
        prev = 0
        for w in ln.words:
            assert w.start is not None and w.end is not None
            assert prev <= w.start <= w.end
            prev = w.end

    # 2. Japanese char-level alignment against NetEase verbatim
    ne_jp = _make_lddc_lyrics(source=Source.NE, title="群青", artist="YOASOBI", verbatim=True)
    lrc_jp = _make_lddc_lyrics(source=Source.LRCLIB, title="群青", artist="YOASOBI", verbatim=False)
    aligned_jp, m_jp, t_jp = align_lrclib_to_verbatim(lrc_jp, ne_jp)
    assert aligned_jp is not None and (m_jp, t_jp) == (1, 1)
    enh_jp = format_lddc_lyrics_orig_only(aligned_jp, LyricsStyle.ENHANCED_LRC)
    assert "<00:01.000>嗚" in enh_jp and "いつもの" not in enh_jp  # split into CJK/kana word units

    # 3. Unrelated songs fail quality gate cleanly without fabricating timings
    unrelated = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    unrelated["orig"] = LyricsData(
        [
            LyricsLine(1000, 3000, [LyricsWord(None, None, "Completely different melody line one")]),
            LyricsLine(4000, 6000, [LyricsWord(None, None, "Another unrelated verse line two")]),
        ]
    )
    unrelated.types["orig"] = LyricsType.LINEBYLINE
    none_aligned, m_unrel, _ = align_lrclib_to_verbatim(unrelated, kg)
    assert none_aligned is None and m_unrel == 0

    # 4. LyricsStyle.NONE skips network search completely
    called = False

    def _boom(*_a, **_kw):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(lyrics_service, "search", _boom)
    best_none, cands_none = fetch_best_lyrics("Starboy", ["The Weeknd"], style=LyricsStyle.NONE)
    assert best_none is None and cands_none == [] and called is False


def test_align_lrclib_traditional_to_simplified_and_portable_lddc_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    import logging
    import sys

    # 1. Traditional Chinese LRCLIB text aligns accurately against Simplified Chinese verbatim source
    #    while preserving Traditional Chinese characters in the final Enhanced LRC output.
    sinfo_qq = SongInfo(source=Source.QM, title="愛與夢", artist=Artist(["歌手"]), duration=180000)
    qq_simp = Lyrics(LyricInfo(source=Source.QM, songinfo=sinfo_qq))
    qq_simp["orig"] = LyricsData(
        [
            LyricsLine(
                10000,
                13000,
                [
                    LyricsWord(10000, 10500, "爱"),
                    LyricsWord(10500, 11000, "这"),
                    LyricsWord(11000, 11500, "梦"),
                    LyricsWord(11500, 12000, "风"),
                    LyricsWord(12000, 12500, "云"),
                    LyricsWord(12500, 13000, "声"),
                ],
            )
        ]
    )
    qq_simp.types["orig"] = LyricsType.VERBATIM

    sinfo_lrc = SongInfo(source=Source.LRCLIB, title="愛與夢", artist=Artist(["歌手"]), duration=180000)
    lrc_trad = Lyrics(LyricInfo(source=Source.LRCLIB, songinfo=sinfo_lrc))
    lrc_trad["orig"] = LyricsData([LyricsLine(10200, 13200, [LyricsWord(None, None, "愛這夢風雲聲")])])
    lrc_trad.types["orig"] = LyricsType.LINEBYLINE

    aligned, matched, total = align_lrclib_to_verbatim(lrc_trad, qq_simp)
    assert aligned is not None and (matched, total) == (1, 1)
    enh = format_lddc_lyrics_orig_only(aligned, LyricsStyle.ENHANCED_LRC, ms_digits=3)
    assert "<00:10.200>愛<00:10.700>這<00:11.200>夢<00:11.700>風<00:12.200>雲<00:12.700>聲" in enh

    # 2. Portable LDDC path shim points all LDDC dirs into <app_root>/cache/lddc (never AppData)
    prev_paths = sys.modules.pop("LDDC.common.paths", None)
    try:
        lddc_root = lyrics_service._install_portable_lddc_paths(app_root=tmp_path)
        assert lddc_root == tmp_path / "cache" / "lddc"
        shim = sys.modules["LDDC.common.paths"]
        assert shim.data_dir == tmp_path / "cache" / "lddc"
        assert shim.cache_dir == tmp_path / "cache" / "lddc" / "cache"
        assert shim.log_dir == tmp_path / "cache" / "lddc" / "logs"
        assert shim.config_dir == tmp_path / "cache" / "lddc" / "config"
        assert shim.cache_dir.is_dir()
    finally:
        if prev_paths is not None:
            sys.modules["LDDC.common.paths"] = prev_paths

    # 3. _neuter_lddc_logger detaches FileHandler and cleans empty log file
    fake_log_dir = tmp_path / "lddc_logs"
    fake_log_dir.mkdir()
    fake_log_file = fake_log_dir / "2026.12.14.log"
    lddc_logger = logging.getLogger("LDDC")
    fh = logging.FileHandler(fake_log_file, encoding="utf-8")
    lddc_logger.addHandler(fh)
    lyrics_service._neuter_lddc_logger()
    assert not any(isinstance(h, logging.FileHandler) for h in lddc_logger.handlers)
    assert not fake_log_file.exists()
