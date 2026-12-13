"""Tests for LDDC verbatim original-only lyrics formatting and fallback precedence."""

from __future__ import annotations

from LDDC.common.models import Artist, LyricInfo, Lyrics, LyricsData, LyricsLine, LyricsType, LyricsWord, SongInfo, Source

from music_toolbox import lyrics_service
from music_toolbox.lyrics_service import (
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

    verbatim = format_lddc_lyrics_orig_only(lyr, LyricsStyle.VERBATIM_LRC, ms_digits=2)
    assert "[00:01.00]嗚呼[00:01.80]いつもの[00:03.00]" in verbatim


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
    assert len(all_cands) == 3  # restored KG + censored KG + LRCLIB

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
