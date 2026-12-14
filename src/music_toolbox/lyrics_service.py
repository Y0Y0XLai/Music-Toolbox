"""LDDC verbatim original-only lyrics fetcher with profanity uncensoring and GD fallback."""

from __future__ import annotations

import bisect
import logging
import queue
import re
import sqlite3
import statistics
import sys
import threading
import time
import types
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .config import CACHE_LDDC_DIR_NAME, get_cache_path
from .matcher import detect_variant_tokens, normalize_trad_to_simp, strip_benign_edition
from .models import DownloadCancelledError, LyricResult, LyricsStyle

if TYPE_CHECKING:
    from LDDC.common.models import (
        Lyrics,
        LyricsData,
        LyricsFormat,
        LyricsLine,
        LyricsType,
        LyricsWord,
        SearchType,
        SongInfo,
        Source,
    )
    from LDDC.common.time import ms2formattime, ms2roundedtime
    from LDDC.core.algorithm import calculate_artist_score, calculate_title_score, text_difference
    from LDDC.core.api.lyrics import get_lyrics, search
    from LDDC.core.converter.lrc import lyrics_line2str

    _DEFAULT_LDDC_SEARCH = search

_LDDC_LOAD_LOCK = threading.Lock()
_LDDC_LOADED = False
_LDDC_EXPORT_NAMES = frozenset(
    {
        "Lyrics",
        "LyricsData",
        "LyricsFormat",
        "LyricsLine",
        "LyricsType",
        "LyricsWord",
        "SearchType",
        "SongInfo",
        "Source",
        "ms2formattime",
        "ms2roundedtime",
        "calculate_artist_score",
        "calculate_title_score",
        "text_difference",
        "get_lyrics",
        "search",
        "lyrics_line2str",
        "_DEFAULT_LDDC_SEARCH",
    }
)
_SOURCE_NAMES: dict[Any, str] = {}
_SOURCE_PRIORITY: dict[Any, int] = {}


def _install_portable_lddc_paths(app_root: Path | None = None) -> Path:
    """Redirect LDDC's cache/config/log directories into `<app_root>/cache/lddc` before LDDC initializes."""
    lddc_root = get_cache_path(CACHE_LDDC_DIR_NAME, app_root=app_root)
    existing = sys.modules.get("LDDC.common.paths")
    if existing is not None:
        return Path(getattr(existing, "data_dir", lddc_root))

    cache_dir = lddc_root / "cache"
    log_dir = lddc_root / "logs"
    config_dir = lddc_root / "config"
    auto_save_dir = lddc_root / "auto_save"
    default_save_lyrics_dir = lddc_root / "lyrics"
    cache_dir.mkdir(parents=True, exist_ok=True)

    def create_directories(dirs: list[Path]) -> None:
        for directory in dirs:
            directory.mkdir(parents=True, exist_ok=True)

    paths_mod = types.ModuleType("LDDC.common.paths")
    paths_mod.__all__ = [  # type: ignore[attr-defined]
        "auto_save_dir",
        "cache_dir",
        "config_dir",
        "data_dir",
        "default_save_lyrics_dir",
        "log_dir",
    ]
    paths_mod.config_dir = config_dir  # type: ignore[attr-defined]
    paths_mod.data_dir = lddc_root  # type: ignore[attr-defined]
    paths_mod.cache_dir = cache_dir  # type: ignore[attr-defined]
    paths_mod.log_dir = log_dir  # type: ignore[attr-defined]
    paths_mod.auto_save_dir = auto_save_dir  # type: ignore[attr-defined]
    paths_mod.default_save_lyrics_dir = default_save_lyrics_dir  # type: ignore[attr-defined]
    paths_mod.command_line = None  # type: ignore[attr-defined]
    paths_mod.create_directories = create_directories  # type: ignore[attr-defined]
    sys.modules["LDDC.common.paths"] = paths_mod
    try:
        import LDDC.common as lddc_common

        lddc_common.paths = paths_mod  # type: ignore[attr-defined]
    except Exception:
        pass
    return lddc_root


def _neuter_lddc_logger() -> None:
    """Restore Qt's global message handler and detach LDDC's unrotated FileHandler."""
    try:
        from PySide6.QtCore import qInstallMessageHandler

        qInstallMessageHandler(None)
    except Exception:
        pass
    try:
        lddc_log = logging.getLogger("LDDC")
        lddc_log.setLevel(logging.ERROR)
        for handler in list(lddc_log.handlers):
            if isinstance(handler, logging.FileHandler):
                log_file = Path(getattr(handler, "baseFilename", ""))
                lddc_log.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
                if log_file.is_file():
                    try:
                        log_file.unlink(missing_ok=True)
                        if log_file.parent.is_dir() and not any(log_file.parent.iterdir()):
                            log_file.parent.rmdir()
                    except OSError:
                        pass
    except Exception:
        pass


def _ensure_lddc_loaded() -> None:
    """Import LDDC lazily on first lyric fetch/format so app startup never blocks on LDDC initialization."""
    global _LDDC_LOADED
    if _LDDC_LOADED:
        return
    with _LDDC_LOAD_LOCK:
        if _LDDC_LOADED:
            return
        _install_portable_lddc_paths()
        from LDDC.common.models import (
            Lyrics,
            LyricsData,
            LyricsFormat,
            LyricsLine,
            LyricsType,
            LyricsWord,
            SearchType,
            SongInfo,
            Source,
        )
        from LDDC.common.time import ms2formattime, ms2roundedtime
        from LDDC.core.algorithm import calculate_artist_score, calculate_title_score, text_difference
        from LDDC.core.api.lyrics import get_lyrics, search
        from LDDC.core.converter.lrc import lyrics_line2str

        _neuter_lddc_logger()

        g = globals()
        for k, v in {
            "Lyrics": Lyrics,
            "LyricsData": LyricsData,
            "LyricsFormat": LyricsFormat,
            "LyricsLine": LyricsLine,
            "LyricsType": LyricsType,
            "LyricsWord": LyricsWord,
            "SearchType": SearchType,
            "SongInfo": SongInfo,
            "Source": Source,
            "ms2formattime": ms2formattime,
            "ms2roundedtime": ms2roundedtime,
            "calculate_artist_score": calculate_artist_score,
            "calculate_title_score": calculate_title_score,
            "text_difference": text_difference,
            "get_lyrics": get_lyrics,
            "search": search,
            "lyrics_line2str": lyrics_line2str,
            "_DEFAULT_LDDC_SEARCH": search,
        }.items():
            g.setdefault(k, v)
        _SOURCE_NAMES.update(
            {
                Source.QM: "QQ音樂",
                Source.KG: "酷狗",
                Source.NE: "網易雲",
                Source.LRCLIB: "LRCLIB",
            }
        )
        _SOURCE_PRIORITY.update(
            {
                Source.QM: 0,
                Source.KG: 1,
                Source.NE: 2,
                Source.LRCLIB: 3,
            }
        )
        _LDDC_LOADED = True


def __getattr__(name: str) -> Any:
    if name in _LDDC_EXPORT_NAMES:
        _ensure_lddc_loaded()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_LDDC_TUNE_LOCK = threading.Lock()
_LDDC_TUNED = False
_LDDC_CACHE_RECOVER_LOCK = threading.Lock()
_LAST_CACHE_RECOVER_AT = 0.0
_LOGGER = logging.getLogger("music_toolbox.lyrics_service")

_LYRIC_SOURCE_HEALTH_LOCK = threading.Lock()
_LYRIC_SOURCE_FAILURES: dict[Any, tuple[int, float]] = {}
_LYRIC_SOURCE_COOLDOWN_SEC = 45.0


def reset_lyric_source_health() -> None:
    """Clear per-source LDDC failure cooldowns (invoked on explicit user retry/refetch)."""
    with _LYRIC_SOURCE_HEALTH_LOCK:
        _LYRIC_SOURCE_FAILURES.clear()


def _is_lyric_source_cooled_down(source: Source) -> bool:
    now = time.monotonic()
    with _LYRIC_SOURCE_HEALTH_LOCK:
        entry = _LYRIC_SOURCE_FAILURES.get(source)
        if entry is None:
            return False
        _, until = entry
        if until > now:
            return True
        if until > 0.0:
            _LYRIC_SOURCE_FAILURES.pop(source, None)
        return False


def _record_lyric_source_outcome(source: Source, *, failed: bool) -> None:
    now = time.monotonic()
    with _LYRIC_SOURCE_HEALTH_LOCK:
        if not failed:
            _LYRIC_SOURCE_FAILURES.pop(source, None)
            return
        prev_cnt, _ = _LYRIC_SOURCE_FAILURES.get(source, (0, 0.0))
        cnt = prev_cnt + 1
        until = (now + _LYRIC_SOURCE_COOLDOWN_SEC) if cnt >= 2 else 0.0
        _LYRIC_SOURCE_FAILURES[source] = (cnt, until)

_CORRUPT_SQLITE_MARKERS = (
    "malformed",
    "not a database",
    "disk i/o error",
    "database corruption",
    "corrupt",
)


def _is_corrupt_sqlite_error(exc: BaseException) -> bool:
    """Detect SQLite / diskcache database corruption exceptions."""
    cur: BaseException | None = exc
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        if isinstance(cur, (sqlite3.DatabaseError, sqlite3.OperationalError)):
            msg = str(cur).lower()
            if isinstance(cur, sqlite3.DatabaseError) or any(m in msg for m in _CORRUPT_SQLITE_MARKERS):
                return True
        msg = str(cur).lower()
        if any(m in msg for m in _CORRUPT_SQLITE_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def recover_lddc_cache(*, cache_obj: Any = None, cache_dir_override: Path | None = None) -> bool:
    """Safely clear and rebuild a corrupted LDDC diskcache SQLite store (rate-limited & thread-safe)."""
    global _LAST_CACHE_RECOVER_AT
    with _LDDC_CACHE_RECOVER_LOCK:
        now = time.monotonic()
        if cache_obj is None and cache_dir_override is None and (now - _LAST_CACHE_RECOVER_AT) < 10.0:
            return False
        _LAST_CACHE_RECOVER_AT = now
        try:
            target_cache = cache_obj
            target_dir = cache_dir_override
            if target_cache is None:
                from LDDC.common.data.cache import cache as lddc_cache
                target_cache = lddc_cache
            if target_dir is None:
                from LDDC.common.paths import cache_dir as lddc_cache_dir
                target_dir = Path(lddc_cache_dir)

            try:
                target_cache.close()
            except Exception:
                pass

            if target_dir is not None and target_dir.is_dir():
                for entry in list(target_dir.iterdir()):
                    if entry.is_file() and entry.name.startswith("cache.db"):
                        try:
                            entry.unlink(missing_ok=True)
                        except OSError:
                            pass
            try:
                target_cache.clear()
            except Exception:
                pass
            _LOGGER.warning("Recovered corrupted LDDC diskcache under %s", target_dir)
            return True
        except Exception:
            _LOGGER.exception("Failed to recover LDDC diskcache")
            return False


def _call_lddc_resilient(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke an LDDC API call, automatically rebuilding diskcache once on SQLite corruption."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        if _is_corrupt_sqlite_error(exc) and recover_lddc_cache():
            return fn(*args, **kwargs)
        raise


def _maybe_tune_lddc_clients() -> None:
    """Extend LDDC httpx Keep-Alive expiry (5s -> 60s) and cap timeouts across all cloud lyric APIs."""
    global _LDDC_TUNED
    if _LDDC_TUNED or search is not _DEFAULT_LDDC_SEARCH:
        return
    with _LDDC_TUNE_LOCK:
        if _LDDC_TUNED:
            return
        try:
            import httpx
            from LDDC.core.api.lyrics import lyrics_api

            if not getattr(lyrics_api, "inited", False):
                return
            for src, api in getattr(lyrics_api, "cloud_apis", {}).items():
                client = getattr(api, "client", None) or getattr(api, "session", None)
                if isinstance(client, httpx.Client):
                    transport = getattr(client, "_transport", None)
                    pool = getattr(transport, "_pool", None)
                    if pool is not None and hasattr(pool, "_keepalive_expiry"):
                        pool._keepalive_expiry = 60.0
                    if src == Source.LRCLIB:
                        client.timeout = httpx.Timeout(12.0, connect=6.0)
                    else:
                        client.timeout = httpx.Timeout(15.0, connect=6.0)
            _LDDC_TUNED = True
        except Exception:
            _LDDC_TUNED = True

_CENSOR_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9'*])(?:[A-Za-z]+\*{2,}[A-Za-z']*|[A-Za-z']*\*{2,}[A-Za-z]+|[A-Za-z]+\*+[A-Za-z']+|\*{4,})(?![A-Za-z0-9'*])"
)
_ALIGN_TOKEN_RE = re.compile(r"[A-Za-z0-9'*]+")
_CREDIT_LINE_RE = re.compile(r"\*{2,}\s*(?:歌詞|歌词|music|powered)", re.IGNORECASE)
_META_HEADER_LINE_RE = re.compile(r"^\[[a-zA-Z]+:[^\]]*\]$")
_TIMESTAMP_TAG_RE = re.compile(r"[\[<]\d{1,3}:\d{2}(?:\.\d{1,3})?[\]>]")
_SHIFT_TS_RE = re.compile(r"([\[<])(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?([\]>])")
_FIRST_LINE_TS_RE = re.compile(r"^\s*\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")
_LYRIC_UNIT_RE = re.compile(
    r"[A-Za-z0-9']+[^\sA-Za-z0-9'\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]*\s*"
    r"|[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af][^\sA-Za-z0-9'\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]*\s*"
    r"|\S+\s*"
)


def _parse_ts_parts(mm: int, ss: int, frac: str | None) -> tuple[int, int]:
    if frac is None:
        ms_part = 0
        digits = 0
    elif len(frac) == 1:
        ms_part = int(frac) * 100
        digits = 1
    elif len(frac) == 2:
        ms_part = int(frac) * 10
        digits = 2
    else:
        ms_part = int(frac[:3])
        digits = 3
    return (mm * 60 + ss) * 1000 + ms_part, digits


def shift_lrc_timestamps(text: str, offset_ms: int) -> str:
    """Shift all bracket/angle LRC timestamps in `text` by `offset_ms`, clamping at 0."""
    if not text or offset_ms == 0:
        return text

    def _replace(match: re.Match[str]) -> str:
        open_br, m_str, s_str, frac, close_br = match.groups()
        base_ms, digits = _parse_ts_parts(int(m_str), int(s_str), frac)
        shifted = max(0, base_ms + offset_ms)
        total_s, rem_ms = divmod(shifted, 1000)
        m_out, s_out = divmod(total_s, 60)
        if digits == 0:
            body = f"{m_out:02d}:{s_out:02d}"
        elif digits == 1:
            body = f"{m_out:02d}:{s_out:02d}.{rem_ms // 100:01d}"
        elif digits == 2:
            body = f"{m_out:02d}:{s_out:02d}.{rem_ms // 10:02d}"
        else:
            body = f"{m_out:02d}:{s_out:02d}.{rem_ms:03d}"
        return f"{open_br}{body}{close_br}"

    had_trailing_nl = text.endswith("\n")
    out_lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if (
            not stripped
            or _META_HEADER_LINE_RE.match(stripped)
            or _CREDIT_LINE_RE.search(stripped)
            or stripped.startswith("[999:")
        ):
            out_lines.append(line)
        else:
            out_lines.append(_SHIFT_TS_RE.sub(_replace, line))
    res = "\n".join(out_lines)
    if had_trailing_nl:
        res += "\n"
    return res


def _shift_track_lines(track_lines: LyricsData, offset_ms: int) -> LyricsData:
    new_lines: list[LyricsLine] = []
    for line in track_lines:
        l_start = max(0, line.start + offset_ms) if line.start is not None else None
        l_end = max(0, line.end + offset_ms) if line.end is not None else None
        new_words = [
            LyricsWord(
                max(0, w.start + offset_ms) if w.start is not None else None,
                max(0, w.end + offset_ms) if w.end is not None else None,
                w.text,
            )
            for w in line.words
        ]
        new_lines.append(LyricsLine(l_start, l_end, new_words))
    return LyricsData(new_lines)


def shift_lddc_lyrics(lyrics: Any, offset_ms: int) -> Any:
    """Return a copy of LDDC `Lyrics` with original (and translation if present) timestamps shifted."""
    _ensure_lddc_loaded()
    orig_lines = lyrics.get("orig")
    if offset_ms == 0 or not orig_lines:
        return lyrics
    shifted = Lyrics(lyrics.info)
    shifted.types = dict(lyrics.types)
    shifted.tags = dict(lyrics.tags)
    shifted["orig"] = _shift_track_lines(orig_lines, offset_ms)
    ts_lines = lyrics.get("ts")
    if ts_lines:
        shifted["ts"] = _shift_track_lines(ts_lines, offset_ms)
    return shifted


def parse_lyric_timestamps(text: str) -> list[tuple[float, int]]:
    """Build a sorted index of `(timestamp_sec, logical_line_idx)` for O(log N) live sync lookup."""
    if not text:
        return []
    entries: list[tuple[float, int]] = []
    for idx, raw_line in enumerate(text.splitlines()):
        stripped = raw_line.strip()
        if not stripped or _META_HEADER_LINE_RE.match(stripped) or _CREDIT_LINE_RE.search(stripped):
            continue
        m = _FIRST_LINE_TS_RE.match(stripped)
        if m is None:
            continue
        ms_val, _ = _parse_ts_parts(int(m.group(1)), int(m.group(2)), m.group(3))
        if ms_val >= 900 * 60 * 1000:
            continue
        entries.append((ms_val / 1000.0, idx))
    entries.sort(key=lambda pair: (pair[0], pair[1]))
    return entries


def find_active_lyric_line_from_index(index: list[tuple[float, int]], position_sec: float) -> int | None:
    """Lookup active logical line index from a pre-parsed timestamp index in O(log N)."""
    if not index:
        return None
    threshold = max(0.0, float(position_sec)) + 0.05
    pos = bisect.bisect_right(index, (threshold, 10**9))
    if pos <= 0:
        return None
    return index[pos - 1][1]


def parse_line_timestamp_sec(line_text: str) -> float | None:
    """Extract the leading LRC timestamp in seconds from one lyric line, or None."""
    stripped = (line_text or "").strip()
    if not stripped or _META_HEADER_LINE_RE.match(stripped) or stripped.startswith("[999:"):
        return None
    m = _FIRST_LINE_TS_RE.match(stripped)
    if not m:
        return None
    ms_val, _ = _parse_ts_parts(int(m.group(1)), int(m.group(2)), m.group(3))
    if ms_val >= 900 * 60 * 1000:
        return None
    return ms_val / 1000.0


def strip_lrc_timestamps(lrc_text: str) -> str:
    """Convert timed LRC/Enhanced LRC text into clean timestamp-free plain text lyrics."""
    if not lrc_text:
        return ""
    out_lines: list[str] = []
    for raw_line in lrc_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _META_HEADER_LINE_RE.match(stripped):
            continue
        if _CREDIT_LINE_RE.search(stripped):
            continue
        clean = _TIMESTAMP_TAG_RE.sub("", stripped).strip()
        if clean:
            out_lines.append(clean)
    return ("\n".join(out_lines) + "\n") if out_lines else ""


def count_censored_tokens(text: str) -> int:
    """Count profanity-masked tokens (e.g. f**k, b***h, *****) while ignoring credit banners."""
    if not text:
        return 0
    total = 0
    for line in text.splitlines():
        if _CREDIT_LINE_RE.search(line):
            continue
        # Strip leading [tag:...] metadata headers like [ti:...], [ar:...], [al:...]
        stripped = re.sub(r"^\[[a-zA-Z]+:[^\]]*\]$", "", line.strip())
        if not stripped:
            continue
        # Strip inline timestamps with empty string so character-split masks (e.g. f<ts>*<ts>*<ts>k) stay contiguous
        clean_line = re.sub(r"[\[<]\d{2,3}:\d{2}\.\d{2,3}[\]>]", "", stripped)
        total += len(_CENSOR_TOKEN_RE.findall(clean_line))
    return total


def _line_text(line: LyricsLine) -> str:
    return "".join(w.text for w in line.words)


def _line_start_ms(line: LyricsLine) -> int | None:
    if line.words and line.words[0].start is not None:
        return line.words[0].start
    return line.start


def _mask_matches_word(mask_tok: str, ref_tok: str) -> bool:
    """Check whether an uncensored English word plausibly matches a *-masked token."""
    m = mask_tok.lower().strip("'")
    r = ref_tok.lower().strip("'")
    if "*" not in m or "*" in r or not r.isalpha():
        return False

    if set(m) == {"*"}:
        return len(m) >= 4 and abs(len(r) - len(m)) <= 2

    if abs(len(r) - len(m)) > 3:
        return False

    parts = re.split(r"(\*+)", m)
    regex_parts = ["^"]
    for part in parts:
        if not part:
            continue
        if set(part) == {"*"}:
            k = len(part)
            regex_parts.append(f"[a-z]{{{max(1, k - 2)},{k + 3}}}")
        else:
            regex_parts.append(re.escape(part))
    if m.endswith("in") and r.endswith("ing"):
        regex_parts.append("g?")
    elif m.endswith("ing") and r.endswith("in"):
        # Allow mother****kin vs motherfucking if trailing g omitted
        if regex_parts[-1].endswith("g"):
            regex_parts[-1] = regex_parts[-1][:-1] + "g?"
    regex_parts.append("$")
    return bool(re.match("".join(regex_parts), r))


def _preserve_case(mask_tok: str, ref_tok: str, is_line_start: bool) -> str:
    if mask_tok and mask_tok[0].isalpha():
        return ref_tok[0].upper() + ref_tok[1:] if mask_tok[0].isupper() else ref_tok.lower()
    if is_line_start and ref_tok:
        return ref_tok[0].upper() + ref_tok[1:]
    return ref_tok.lower()


def _best_reference_line(
    target_line: LyricsLine,
    ref_lines: list[LyricsLine],
) -> LyricsLine | None:
    t_ms = _line_start_ms(target_line)
    t_text = _line_text(target_line)
    t_words = [m.group(0).lower() for m in _ALIGN_TOKEN_RE.finditer(t_text) if "*" not in m.group(0)]

    candidates: list[LyricsLine] = []
    if t_ms is not None:
        candidates = [
            rl
            for rl in ref_lines
            if (r_ms := _line_start_ms(rl)) is not None and abs(r_ms - t_ms) <= 3500
        ]
    if not candidates:
        candidates = ref_lines

    best_line: LyricsLine | None = None
    best_score = -1.0

    for rl in candidates:
        r_text = _line_text(rl)
        if not r_text.strip() or _CENSOR_TOKEN_RE.search(r_text):
            continue
        r_words = [m.group(0).lower() for m in _ALIGN_TOKEN_RE.finditer(r_text)]
        if not r_words:
            continue

        if t_words:
            overlap = SequenceMatcher(None, t_words, r_words).ratio()
        else:
            overlap = 0.0

        r_ms = _line_start_ms(rl)
        time_bonus = 0.0
        if t_ms is not None and r_ms is not None:
            time_bonus = max(0.0, 1.0 - abs(r_ms - t_ms) / 3500.0) * 0.25

        score = overlap + time_bonus
        if overlap >= 0.45 and score > best_score:
            best_score = score
            best_line = rl

    return best_line


def uncensor_lddc_lyrics(
    verbatim_lyrics: Any,
    reference_lyrics: Any,
) -> tuple[Any, int]:
    """Restore *-masked profanity inside LDDC verbatim lyrics using an uncensored reference, preserving timestamps."""
    _ensure_lddc_loaded()
    orig_lines = verbatim_lyrics.get("orig")
    ref_lines = reference_lyrics.get("orig")
    if not orig_lines or not ref_lines:
        return verbatim_lyrics, 0

    restored_total = 0
    new_lines: list[LyricsLine] = []

    for line in orig_lines:
        full_text = _line_text(line)
        if not _CENSOR_TOKEN_RE.search(full_text):
            new_lines.append(line)
            continue

        ref_line = _best_reference_line(line, list(ref_lines))
        if ref_line is None:
            new_lines.append(line)
            continue

        # Map each masked token in the line to word index + span inside the line
        line_tokens = list(_ALIGN_TOKEN_RE.finditer(full_text))
        ref_tokens = [m.group(0) for m in _ALIGN_TOKEN_RE.finditer(_line_text(ref_line))]
        if not line_tokens or not ref_tokens:
            new_lines.append(line)
            continue

        line_lower = [m.group(0).lower() for m in line_tokens]
        ref_lower = [rt.lower() for rt in ref_tokens]
        matcher = SequenceMatcher(None, line_lower, ref_lower)

        replacements: dict[tuple[int, int], str] = {}
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag != "replace":
                continue
            if i2 - i1 == j2 - j1:
                for k in range(i2 - i1):
                    m_match = line_tokens[i1 + k]
                    m_tok = m_match.group(0)
                    r_tok = ref_tokens[j1 + k]
                    if _CENSOR_TOKEN_RE.fullmatch(m_tok) and _mask_matches_word(m_tok, r_tok):
                        replacements[(m_match.start(), m_match.end())] = _preserve_case(
                            m_tok, r_tok, (i1 + k == 0)
                        )
            else:
                # Handle edge-aligned mismatches like ["*****", "outta"] vs ["bitch", "out", "of"]
                if j2 > j1:
                    m_first = line_tokens[i1]
                    if _CENSOR_TOKEN_RE.fullmatch(m_first.group(0)) and _mask_matches_word(
                        m_first.group(0), ref_tokens[j1]
                    ):
                        replacements[(m_first.start(), m_first.end())] = _preserve_case(
                            m_first.group(0), ref_tokens[j1], (i1 == 0)
                        )
                    m_last = line_tokens[i2 - 1]
                    if (
                        (m_last.start(), m_last.end()) not in replacements
                        and _CENSOR_TOKEN_RE.fullmatch(m_last.group(0))
                        and _mask_matches_word(m_last.group(0), ref_tokens[j2 - 1])
                    ):
                        replacements[(m_last.start(), m_last.end())] = _preserve_case(
                            m_last.group(0), ref_tokens[j2 - 1], (i2 - 1 == 0)
                        )

        if not replacements:
            new_lines.append(line)
            continue

        # Apply character-span replacements across single or multi-LyricsWord spans
        char_map: dict[int, tuple[tuple[int, int], str]] = {}
        for span, rep in replacements.items():
            for pos in range(span[0], span[1]):
                char_map[pos] = (span, rep)

        new_words: list[LyricsWord] = []
        cursor = 0
        for w in line.words:
            w_start = cursor
            w_end = cursor + len(w.text)
            cursor = w_end

            if not any(pos in char_map for pos in range(w_start, w_end)):
                new_words.append(w)
                continue

            out_chars: list[str] = []
            for pos in range(w_start, w_end):
                entry = char_map.get(pos)
                if entry is None:
                    out_chars.append(full_text[pos])
                else:
                    (s0, s1), rep = entry
                    if len(rep) == (s1 - s0):
                        out_chars.append(rep[pos - s0])
                    elif pos == s0:
                        out_chars.append(rep)
            new_words.append(LyricsWord(w.start, w.end, "".join(out_chars)))

        restored_total += len(replacements)
        new_lines.append(LyricsLine(line.start, line.end, new_words))

    if restored_total == 0:
        return verbatim_lyrics, 0

    patched_lyrics = Lyrics(verbatim_lyrics.info)
    patched_lyrics.types = dict(verbatim_lyrics.types)
    patched_lyrics.tags = dict(verbatim_lyrics.tags)
    patched_lyrics["orig"] = LyricsData(new_lines)
    if "ts" in verbatim_lyrics:
        patched_lyrics["ts"] = verbatim_lyrics["ts"]
    return patched_lyrics, restored_total


def _norm_align_chars(text: str) -> tuple[str, list[int]]:
    """Return normalized lowercase/simplified alphanumeric & CJK sequence and each char's original index."""
    chars: list[str] = []
    orig_indices: list[int] = []
    for idx, ch in enumerate(text):
        n = normalize_trad_to_simp(unicodedata.normalize("NFKC", ch)).lower()
        for sub in n:
            if sub.isalnum():
                chars.append(sub)
                orig_indices.append(idx)
    return "".join(chars), orig_indices


def _split_lyric_units(text: str) -> list[tuple[int, int, str]]:
    """Split a lyric line into word units (Latin) and char units (CJK/Kana/Hangul) covering every character."""
    units: list[tuple[int, int, str]] = []
    pos = 0
    for m in _LYRIC_UNIT_RE.finditer(text):
        if m.start() > pos:
            if units:
                u0, _, ut = units[-1]
                units[-1] = (u0, m.start(), ut + text[pos : m.start()])
            else:
                units.append((pos, m.start(), text[pos : m.start()]))
        units.append((m.start(), m.end(), m.group(0)))
        pos = m.end()
    if pos < len(text):
        if units:
            u0, _, ut = units[-1]
            units[-1] = (u0, len(text), ut + text[pos:])
        else:
            units.append((pos, len(text), text[pos:]))
    return units


def _line_align_similarity(ref_norm: str, verb_raw: str, verb_norm: str) -> float:
    if not ref_norm or not verb_norm:
        return 0.0
    if "*" in verb_raw:
        # Compensate for censored tokens in verbatim source so explicit LRCLIB lines still match strongly
        mask_chars = verb_raw.count("*")
        sim = SequenceMatcher(None, ref_norm, verb_norm).ratio()
        boost = min(0.28, mask_chars / max(4, len(ref_norm)))
        return min(1.0, sim + boost)
    return SequenceMatcher(None, ref_norm, verb_norm).ratio()


def _verbatim_char_timeline(verb_line: LyricsLine) -> tuple[str, list[tuple[int, int] | None]]:
    """Expand a verbatim LyricsLine into a per-character (start_ms, end_ms) timeline."""
    parts: list[str] = []
    timeline: list[tuple[int, int] | None] = []
    for w in verb_line.words:
        txt = w.text or ""
        if not txt:
            continue
        parts.append(txt)
        n = len(txt)
        if w.start is not None:
            w_s = int(w.start)
            w_e = int(w.end) if w.end is not None and w.end >= w_s else w_s
            span = max(0, w_e - w_s)
            for k in range(n):
                c0 = w_s + int(round((span * k) / n))
                c1 = w_s + int(round((span * (k + 1)) / n))
                timeline.append((c0, max(c0, c1)))
        else:
            timeline.extend([None] * n)
    return "".join(parts), timeline


def align_lrclib_to_verbatim(
    lrclib_lyrics: Any,
    verbatim_lyrics: Any,
) -> tuple[Any | None, int, int]:
    """Cross-align LRCLIB synced lines with a verbatim source's real word timestamps to build Enhanced LRC."""
    _ensure_lddc_loaded()
    ref_lines = list(lrclib_lyrics.get("orig") or [])
    verb_lines = list(verbatim_lyrics.get("orig") or [])
    if not ref_lines or not verb_lines or verbatim_lyrics.types.get("orig") != LyricsType.VERBATIM:
        return None, 0, 0

    # Pre-compute normalized forms and start timestamps for verbatim lines
    verb_meta: list[tuple[LyricsLine, int | None, str, str, list[int], list[tuple[int, int] | None]]] = []
    for vl in verb_lines:
        v_raw, v_tl = _verbatim_char_timeline(vl)
        if not v_raw.strip() or not any(t is not None for t in v_tl):
            continue
        v_norm, v_idx = _norm_align_chars(v_raw)
        if not v_norm:
            continue
        verb_meta.append((vl, _line_start_ms(vl), v_raw, v_norm, v_idx, v_tl))
    if not verb_meta:
        return None, 0, 0

    # 1. Estimate global intro/offset difference (ref_start - verb_start) via median of strong text matches
    offset_samples: list[int] = []
    for rl in ref_lines:
        r_start = _line_start_ms(rl)
        r_raw = _line_text(rl).strip()
        if r_start is None or not r_raw:
            continue
        r_norm, _ = _norm_align_chars(r_raw)
        if len(r_norm) < 4:
            continue
        best_sim = 0.0
        best_diff: int | None = None
        for _vl, v_start, v_raw, v_norm, _v_idx, _v_tl in verb_meta:
            if v_start is None or abs(r_start - v_start) > 5000:
                continue
            sim = _line_align_similarity(r_norm, v_raw, v_norm)
            if sim >= 0.75 and sim > best_sim:
                best_sim = sim
                best_diff = r_start - v_start
        if best_diff is not None:
            offset_samples.append(best_diff)
    global_offset_ms = int(round(statistics.median(offset_samples))) if offset_samples else 0

    # 2. Align each LRCLIB line against its closest matching verbatim line
    nonempty_count = 0
    aligned_count = 0
    out_lines: list[LyricsLine] = []

    for i, rl in enumerate(ref_lines):
        r_raw = _line_text(rl)
        r_stripped = r_raw.strip()
        r_start = _line_start_ms(rl)
        next_start: int | None = None
        for nxt in ref_lines[i + 1 :]:
            ns = _line_start_ms(nxt)
            if ns is not None and (r_start is None or ns > r_start):
                next_start = ns
                break
        if not r_stripped:
            continue
        nonempty_count += 1
        r_norm, r_idx = _norm_align_chars(r_stripped)

        best_entry = None
        best_score = -1.0
        if r_norm:
            expected_v = (r_start - global_offset_ms) if r_start is not None else None
            pool = (
                [e for e in verb_meta if e[1] is not None and abs(e[1] - expected_v) <= 4000]
                if expected_v is not None
                else verb_meta
            )
            if not pool:
                pool = verb_meta
            for entry in pool:
                _vl, v_start, v_raw, v_norm, _v_idx, _v_tl = entry
                sim = _line_align_similarity(r_norm, v_raw, v_norm)
                if sim < 0.60:
                    continue
                time_bonus = 0.0
                if expected_v is not None and v_start is not None:
                    time_bonus = max(0.0, 1.0 - abs(v_start - expected_v) / 4000.0) * 0.25
                sc = sim + time_bonus
                if sc > best_score:
                    best_score = sc
                    best_entry = entry

        if best_entry is None:
            l_end = rl.end if rl.end is not None else next_start
            out_lines.append(LyricsLine(r_start, l_end, [LyricsWord(r_start, l_end, r_stripped)]))
            continue

        vl, v_start, _v_raw, v_norm, v_idx, v_tl = best_entry
        if r_start is not None and v_start is not None:
            shift = r_start - v_start
        else:
            shift = global_offset_ms

        # Transfer per-char timestamps across equal aligned spans
        matcher = SequenceMatcher(None, r_norm, v_norm)
        r_char_times: dict[int, tuple[int, int]] = {}
        for tag, a0, a1, b0, b1 in matcher.get_opcodes():
            if tag != "equal":
                continue
            for k in range(a1 - a0):
                vt = v_tl[v_idx[b0 + k]]
                if vt is not None:
                    s_ms = max(0, vt[0] + shift)
                    e_ms = max(s_ms, vt[1] + shift)
                    r_char_times[r_idx[a0 + k]] = (s_ms, e_ms)

        if not r_char_times:
            l_end = rl.end if rl.end is not None else next_start
            out_lines.append(LyricsLine(r_start, l_end, [LyricsWord(r_start, l_end, r_stripped)]))
            continue

        units = _split_lyric_units(r_stripped)
        unit_spans: list[list[int | None]] = []
        for u0, u1, _ut in units:
            hits = [r_char_times[pos] for pos in range(u0, u1) if pos in r_char_times]
            if hits:
                unit_spans.append([min(h[0] for h in hits), max(h[1] for h in hits)])
            else:
                unit_spans.append([None, None])

        # Determine outer line bounds for interpolating any unmatched word spans
        v_end = vl.words[-1].end if (vl.words and vl.words[-1].end is not None) else vl.end
        est_line_start = (
            r_start
            if r_start is not None
            else min(sp[0] for sp in unit_spans if sp[0] is not None)
        )
        est_line_end = (
            max(est_line_start, v_end + shift)
            if v_end is not None
            else max(sp[1] for sp in unit_spans if sp[1] is not None)
        )
        if next_start is not None and next_start > est_line_start:
            est_line_end = min(est_line_end, next_start)

        # Interpolate unmatched gaps linearly by character weight between neighboring known anchors
        n_u = len(units)
        idx_u = 0
        while idx_u < n_u:
            if unit_spans[idx_u][0] is not None:
                idx_u += 1
                continue
            gap_start = idx_u
            while idx_u < n_u and unit_spans[idx_u][0] is None:
                idx_u += 1
            gap_end = idx_u
            t0 = (
                int(unit_spans[gap_start - 1][1])
                if gap_start > 0 and unit_spans[gap_start - 1][1] is not None
                else est_line_start
            )
            t1 = (
                int(unit_spans[gap_end][0])
                if gap_end < n_u and unit_spans[gap_end][0] is not None
                else est_line_end
            )
            t1 = max(t0, t1)
            weights = [max(1, len(units[k][2].strip())) for k in range(gap_start, gap_end)]
            total_w = sum(weights)
            acc = 0
            for offset_k, w_len in enumerate(weights):
                g_s = t0 + int(round((t1 - t0) * acc / total_w))
                acc += w_len
                g_e = t0 + int(round((t1 - t0) * acc / total_w))
                unit_spans[gap_start + offset_k] = [g_s, max(g_s, g_e)]

        # Enforce strictly non-decreasing monotonic bounds within line
        words: list[LyricsWord] = []
        prev_ms = est_line_start
        for (_u0, _u1, u_txt), (ws, we) in zip(units, unit_spans):
            s_val = max(prev_ms, int(ws if ws is not None else prev_ms))
            e_val = max(s_val, int(we if we is not None else s_val))
            if next_start is not None and next_start > est_line_start:
                s_val = min(s_val, next_start)
                e_val = min(e_val, next_start)
            words.append(LyricsWord(s_val, e_val, u_txt))
            prev_ms = e_val

        line_s = words[0].start if words else est_line_start
        line_e = words[-1].end if words else est_line_end
        out_lines.append(LyricsLine(line_s, line_e, words))
        aligned_count += 1

    if nonempty_count == 0 or aligned_count < 1 or (aligned_count / nonempty_count) < 0.50:
        return None, aligned_count, nonempty_count

    synthesized = Lyrics(lrclib_lyrics.info)
    synthesized.types = dict(lrclib_lyrics.types)
    synthesized.types["orig"] = LyricsType.VERBATIM
    synthesized.tags = dict(lrclib_lyrics.tags)
    synthesized["orig"] = LyricsData(out_lines)
    if "ts" in verbatim_lyrics:
        synthesized["ts"] = verbatim_lyrics["ts"]
    return synthesized, aligned_count, nonempty_count


def _match_translation_lines(
    orig_lines: LyricsData,
    ts_lines: LyricsData | None,
) -> list[str | None]:
    """Align translated lines (`ts`) to `orig` lines by timestamp (<= 120ms) or index fallback."""
    if not ts_lines:
        return [None] * len(orig_lines)
    ts_entries: list[tuple[int | None, str]] = [
        (_line_start_ms(tl), _line_text(tl).strip()) for tl in ts_lines
    ]
    ts_entries = [(st, txt) for st, txt in ts_entries if txt and txt != "//"]
    if not ts_entries:
        return [None] * len(orig_lines)

    used: set[int] = set()
    matched: list[str | None] = [None] * len(orig_lines)
    for i, oline in enumerate(orig_lines):
        o_start = _line_start_ms(oline)
        if o_start is None:
            continue
        best_j = -1
        best_diff = 121
        for j, (t_start, _txt) in enumerate(ts_entries):
            if j in used or t_start is None:
                continue
            diff = abs(t_start - o_start)
            if diff < best_diff:
                best_diff = diff
                best_j = j
        if best_j >= 0:
            used.add(best_j)
            matched[i] = ts_entries[best_j][1]
    return matched


def format_lddc_lyrics_orig_only(
    lyrics: Any,
    style: LyricsStyle,
    ms_digits: int = 3,
    title: str = "",
    artist: str = "",
    album: str = "",
    *,
    include_translation: bool = False,
) -> str:
    """Format LDDC Lyrics using original lines (`orig`), optionally interleaving aligned translations (`ts`)."""
    _ensure_lddc_loaded()
    orig_lines = lyrics.get("orig")
    if not orig_lines:
        return ""

    aligned_ts = (
        _match_translation_lines(orig_lines, lyrics.get("ts"))
        if include_translation
        else [None] * len(orig_lines)
    )

    if style == LyricsStyle.NONE:
        return ""
    if style == LyricsStyle.PLAIN_TEXT:
        plain_lines: list[str] = []
        for idx, line in enumerate(orig_lines):
            text = _line_text(line).strip()
            if not text:
                continue
            plain_lines.append(text)
            tr = aligned_ts[idx]
            if tr and tr != text:
                plain_lines.append(tr)
        return ("\n".join(plain_lines) + "\n") if plain_lines else ""

    orig_type = lyrics.types.get("orig")
    if orig_type == LyricsType.VERBATIM:
        match style:
            case LyricsStyle.ENHANCED_LRC:
                fmt = LyricsFormat.ENHANCEDLRC
            case _:
                fmt = LyricsFormat.LINEBYLINELRC
    else:
        fmt = LyricsFormat.LINEBYLINELRC

    ms_converter = ms2roundedtime if ms_digits == 2 else ms2formattime

    header_lines: list[str] = []
    if title:
        header_lines.append(f"[ti:{title}]")
    if artist:
        header_lines.append(f"[ar:{artist}]")
    if album:
        header_lines.append(f"[al:{album}]")

    body_lines: list[str] = []
    for idx, line in enumerate(orig_lines):
        line_start = _line_start_ms(line)
        line_end = (
            line.words[-1].end
            if line.words and line.words[-1].end is not None
            else line.end
        )
        rendered = lyrics_line2str(
            line,
            fmt,
            line_start_time=line_start,
            line_end_time=line_end,
            ms_converter=ms_converter,
        )
        if rendered.strip():
            body_lines.append(rendered)
            tr = aligned_ts[idx]
            orig_plain = _line_text(line).strip()
            if tr and tr != orig_plain:
                ts_prefix = f"[{ms_converter(max(0, line_start))}]" if line_start is not None else ""
                body_lines.append(f"{ts_prefix}{tr}")

    if not body_lines:
        return ""
    if header_lines:
        return "\n".join(header_lines) + "\n\n" + "\n".join(body_lines) + "\n"
    return "\n".join(body_lines) + "\n"


def reformat_lyric_result(
    result: LyricResult,
    style: LyricsStyle,
    ms_digits: int = 3,
    title: str = "",
    artist: str = "",
    album: str = "",
    *,
    include_translation: bool = False,
) -> str:
    """Re-render an existing LyricResult into a different LyricsStyle locally without re-fetching."""
    if style == LyricsStyle.NONE:
        return ""
    if result.raw_lyrics is not None:
        return format_lddc_lyrics_orig_only(
            result.raw_lyrics,
            style=style,
            ms_digits=ms_digits,
            title=title,
            artist=artist,
            album=album,
            include_translation=include_translation,
        )
    base_text = result.raw_text or result.text
    if style == LyricsStyle.PLAIN_TEXT:
        return strip_lrc_timestamps(base_text)
    return base_text


def _score_lddc_song(
    clean_title: str,
    artists: list[str],
    album: str,
    duration_ms: int | None,
    candidate: SongInfo,
    query_variants: set[str],
) -> float | None:
    if duration_ms and candidate.duration and abs(duration_ms - candidate.duration) > 4000:
        return None

    cand_title = candidate.title or ""
    cand_clean_title = strip_benign_edition(cand_title) or cand_title
    title_score = max(
        calculate_title_score(clean_title, cand_title),
        calculate_title_score(clean_title, cand_clean_title),
    )

    cand_artist = candidate.str_artist
    artist_str = " / ".join(a for a in artists if a)
    artist_score = calculate_artist_score(artist_str, cand_artist) if artist_str and cand_artist else None
    album_score = (
        max(text_difference(album.lower(), candidate.album.lower()) * 100, 0.0)
        if album and candidate.album
        else None
    )

    if artist_score is not None:
        if album_score is not None:
            score = max(
                title_score * 0.5 + artist_score * 0.5,
                title_score * 0.5 + artist_score * 0.35 + album_score * 0.15,
            )
        else:
            score = title_score * 0.5 + artist_score * 0.5
    elif album_score is not None:
        score = max(title_score * 0.7 + album_score * 0.3, title_score * 0.8)
    else:
        score = title_score

    if title_score < 35:
        score = max(0.0, score - 35.0)

    cand_variants = detect_variant_tokens(f"{cand_title} {candidate.album or ''}")
    if cand_variants - query_variants:
        score -= 40.0

    return round(score, 2)


def _search_and_fetch_source(
    source: Any,
    clean_title: str,
    artists: list[str],
    album: str,
    duration_ms: int | None,
    style: LyricsStyle,
    ms_digits: int,
    orig_title: str,
    orig_artist: str,
    orig_album: str,
    min_score: float = 50.0,
    cancel_event: threading.Event | None = None,
    include_translation: bool = False,
) -> list[tuple[Any, LyricResult]]:
    _ensure_lddc_loaded()
    if cancel_event is not None and cancel_event.is_set():
        return []
    primary_artist = artists[0] if artists else ""
    keywords: list[str] = []
    if primary_artist:
        keywords.append(f"{primary_artist} {clean_title}".strip())
    keywords.append(clean_title)

    query_variants = detect_variant_tokens(orig_title)
    scored_candidates: list[tuple[float, SongInfo]] = []
    any_ok = False
    any_err = False

    for kw in keywords:
        if cancel_event is not None and cancel_event.is_set():
            return []
        try:
            results = _call_lddc_resilient(search, source, kw, SearchType.SONG, page=1)
            any_ok = True
        except Exception as exc:
            any_err = True
            _LOGGER.debug("LDDC 搜尋失敗 (%s, %s): %s", source.name, kw, exc)
            continue
        _maybe_tune_lddc_clients()

        for item in results:
            if not isinstance(item, SongInfo):
                continue
            sc = _score_lddc_song(clean_title, artists, album, duration_ms, item, query_variants)
            if sc is not None and sc >= min_score:
                scored_candidates.append((sc, item))

        if scored_candidates:
            break

    if any_err and not any_ok:
        _record_lyric_source_outcome(source, failed=True)
        return []
    if any_ok:
        _record_lyric_source_outcome(source, failed=False)

    if not scored_candidates:
        return []

    scored_candidates.sort(key=lambda pair: pair[0], reverse=True)
    fetched: list[tuple[Source, LyricResult]] = []

    for sc, song_info in scored_candidates[:2]:
        if cancel_event is not None and cancel_event.is_set():
            return fetched
        try:
            lyrics = _call_lddc_resilient(get_lyrics, song_info)
        except Exception:
            continue

        try:
            if lyrics.is_inst():
                continue
        except Exception:
            pass

        formatted = format_lddc_lyrics_orig_only(
            lyrics,
            style=style,
            ms_digits=ms_digits,
            title=orig_title or (song_info.title or ""),
            artist=orig_artist or song_info.str_artist,
            album=orig_album or (song_info.album or ""),
            include_translation=include_translation,
        )
        if not formatted.strip():
            continue

        is_verbatim = lyrics.types.get("orig") == LyricsType.VERBATIM
        src_name = _SOURCE_NAMES.get(source, source.name)
        mode_tag = "逐字原文" if is_verbatim else "逐行原文"
        censor_cnt = count_censored_tokens(formatted)
        fetched.append(
            (
                source,
                LyricResult(
                    text=formatted,
                    source_label=f"{src_name}（{mode_tag}）",
                    is_verbatim=is_verbatim,
                    raw_source=source.name,
                    match_score=sc,
                    track_summary=f"{song_info.str_artist} - {song_info.title or ''}".strip(" -"),
                    censor_count=censor_cnt,
                    uncensored_from="",
                    short_source=src_name,
                    raw_lyrics=lyrics,
                ),
            )
        )
        # Skip redundant second get_lyrics round-trip once #1 already yields a clean strong match
        if (is_verbatim and censor_cnt == 0 and sc >= 70.0) or (
            source == Source.LRCLIB and censor_cnt == 0 and sc >= 60.0
        ):
            break

    return fetched


def _run_source_stage(
    sources: tuple[Source, ...],
    *,
    clean_title: str,
    artists: list[str],
    album: str,
    duration_ms: int | None,
    style: LyricsStyle,
    ms_digits: int,
    orig_title: str,
    orig_artist: str,
    orig_album: str,
    cancel_event: threading.Event | None = None,
    straggler_grace_sec: float | None = 3.5,
    stage_timeout_sec: float | None = 18.0,
    include_translation: bool = False,
) -> list[tuple[Source, LyricResult]]:
    if not sources:
        return []
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("已取消")

    active_sources = tuple(src for src in sources if not _is_lyric_source_cooled_down(src))
    if not active_sources:
        # If every source in the stage is cooled down, probe all of them rather than silently returning nothing
        active_sources = sources

    collected: list[tuple[Source, LyricResult]] = []
    results_q: queue.Queue[list[tuple[Source, LyricResult]] | None] = queue.Queue()
    remaining = len(active_sources)
    clean_verbatim_at: float | None = None
    stage_started_at = time.monotonic()

    def _worker(src: Source) -> None:
        try:
            batch = _search_and_fetch_source(
                src,
                clean_title,
                artists,
                album,
                duration_ms,
                style,
                ms_digits,
                orig_title,
                orig_artist,
                orig_album,
                50.0,
                cancel_event,
                include_translation,
            )
            results_q.put(batch)
        except Exception:
            _record_lyric_source_outcome(src, failed=True)
            results_q.put(None)

    # Use daemon threads instead of ThreadPoolExecutor so slow upstream servers never block process exit
    for src in active_sources:
        threading.Thread(target=_worker, args=(src,), name=f"LyricsFetch-{src.name}", daemon=True).start()

    while remaining > 0:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消")
        try:
            batch = results_q.get(timeout=0.15)
        except queue.Empty:
            batch = None
        else:
            remaining -= 1
            if batch:
                collected.extend(batch)
                if clean_verbatim_at is None and any(
                    res.is_verbatim and res.censor_count == 0 and res.match_score >= 80.0
                    for _, res in batch
                ):
                    clean_verbatim_at = time.monotonic()

        now = time.monotonic()
        if (
            remaining > 0
            and straggler_grace_sec is not None
            and clean_verbatim_at is not None
            and (now - clean_verbatim_at >= straggler_grace_sec)
        ):
            break
        if (
            remaining > 0
            and stage_timeout_sec is not None
            and (now - stage_started_at >= stage_timeout_sec)
        ):
            break

    return collected


def fetch_best_lyrics(
    title: str,
    artists: list[str],
    album: str = "",
    duration_sec: float | None = None,
    style: LyricsStyle = LyricsStyle.ENHANCED_LRC,
    ms_digits: int = 3,
    gd_fallback_fn: Callable[[], str] | None = None,
    cancel_event: threading.Event | None = None,
    *,
    include_translation: bool = False,
    force_refresh: bool = False,
) -> tuple[LyricResult | None, list[LyricResult]]:
    """Fetch verbatim original lyrics (with optional bilingual translation, LRCLIB cross-alignment & GD fallback)."""
    if style == LyricsStyle.NONE:
        return None, []
    _ensure_lddc_loaded()
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("已取消")
    if force_refresh:
        reset_lyric_source_health()

    clean_title = strip_benign_edition(title) or title.strip()
    if not clean_title:
        return None, []

    orig_artist = " / ".join(a for a in artists if a)
    duration_ms = int(round(duration_sec * 1000)) if duration_sec else None

    # Query verbatim-capable sources and LRCLIB concurrently; straggler_grace_sec prevents slow overseas stalls
    collected = _run_source_stage(
        (Source.QM, Source.KG, Source.NE, Source.LRCLIB),
        clean_title=clean_title,
        artists=artists,
        album=album,
        duration_ms=duration_ms,
        style=style,
        ms_digits=ms_digits,
        orig_title=title,
        orig_artist=orig_artist,
        orig_album=album,
        cancel_event=cancel_event,
        straggler_grace_sec=2.5,
        stage_timeout_sec=18.0,
        include_translation=include_translation,
    )

    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelledError("已取消")

    if collected:
        # Pick best uncensored reference (prefer LRCLIB, else any clean high-scoring source)
        clean_refs = [
            (src, res)
            for src, res in collected
            if res.censor_count == 0 and res.raw_lyrics is not None and res.match_score >= 55.0
        ]
        clean_refs.sort(
            key=lambda pair: (
                0 if pair[0] == Source.LRCLIB else 1,
                -pair[1].match_score,
            )
        )
        best_ref = clean_refs[0][1] if clean_refs else None

        augmented: list[tuple[Source, LyricResult]] = list(collected)
        if best_ref is not None and best_ref.raw_lyrics is not None:
            for src, res in collected:
                if not res.is_verbatim or res.censor_count <= 0 or res.raw_lyrics is None:
                    continue
                if res.raw_lyrics is best_ref.raw_lyrics:
                    continue
                patched_lyrics, restored = uncensor_lddc_lyrics(res.raw_lyrics, best_ref.raw_lyrics)
                if restored > 0:
                    patched_text = format_lddc_lyrics_orig_only(
                        patched_lyrics,
                        style=style,
                        ms_digits=ms_digits,
                        title=title,
                        artist=orig_artist,
                        album=album,
                        include_translation=include_translation,
                    )
                    remaining = count_censored_tokens(patched_text)
                    ref_name = best_ref.short_source or best_ref.raw_source
                    src_name = res.short_source or res.raw_source
                    augmented.append(
                        (
                            src,
                            LyricResult(
                                text=patched_text,
                                source_label=f"{src_name}（逐字原文 · 已還原*）",
                                is_verbatim=True,
                                raw_source=res.raw_source,
                                match_score=res.match_score,
                                track_summary=res.track_summary,
                                censor_count=remaining,
                                uncensored_from=ref_name,
                                short_source=src_name,
                                raw_lyrics=patched_lyrics,
                            ),
                        )
                    )

        # Cross-align LRCLIB clean text with the strongest available verbatim source to synthesize Enhanced LRC
        lrclib_entries = [
            res
            for src, res in collected
            if src == Source.LRCLIB and not res.is_verbatim and res.raw_lyrics is not None
        ]
        verbatim_donors = [
            (src, res)
            for src, res in collected
            if res.is_verbatim and res.raw_lyrics is not None and src != Source.LRCLIB
        ]
        if lrclib_entries and verbatim_donors:
            lrclib_entries.sort(key=lambda r: (0 if r.censor_count == 0 else 1, -r.match_score))
            verbatim_donors.sort(
                key=lambda pair: (
                    _SOURCE_PRIORITY.get(pair[0], 99),
                    -pair[1].match_score,
                )
            )
            best_lrclib = lrclib_entries[0]
            for _v_src, v_res in verbatim_donors:
                aligned_lyr, _matched_n, _tot_n = align_lrclib_to_verbatim(
                    best_lrclib.raw_lyrics,
                    v_res.raw_lyrics,
                )
                if aligned_lyr is None:
                    continue
                aligned_text = format_lddc_lyrics_orig_only(
                    aligned_lyr,
                    style=style,
                    ms_digits=ms_digits,
                    title=title,
                    artist=orig_artist,
                    album=album,
                    include_translation=include_translation,
                )
                if not aligned_text.strip():
                    continue
                donor_name = v_res.short_source or v_res.raw_source
                augmented.append(
                    (
                        Source.LRCLIB,
                        LyricResult(
                            text=aligned_text,
                            source_label=f"LRCLIB（逐字 · 對齊{donor_name}）",
                            is_verbatim=True,
                            raw_source="LRCLIB",
                            match_score=max(best_lrclib.match_score, v_res.match_score),
                            track_summary=best_lrclib.track_summary or v_res.track_summary,
                            censor_count=count_censored_tokens(aligned_text),
                            aligned_from=donor_name,
                            short_source="LRCLIB",
                            raw_lyrics=aligned_lyr,
                        ),
                    )
                )
                break

        best_score = max(res.match_score for _, res in augmented)
        augmented.sort(
            key=lambda pair: (
                0 if pair[1].is_verbatim else 1,
                0 if pair[1].censor_count == 0 else 1,
                0 if (not pair[1].uncensored_from and not pair[1].aligned_from) else 1,
                0 if (best_score - pair[1].match_score) <= 12.0 else 1,
                _SOURCE_PRIORITY.get(pair[0], 99),
                -pair[1].match_score,
            )
        )
        ordered = [res for _, res in augmented]
        return ordered[0], ordered

    if gd_fallback_fn is not None:
        try:
            gd_text = (gd_fallback_fn() or "").strip()
        except Exception:
            gd_text = ""
        if gd_text:
            raw_lrc = gd_text + "\n"
            rendered = strip_lrc_timestamps(raw_lrc) if style == LyricsStyle.PLAIN_TEXT else raw_lrc
            fb = LyricResult(
                text=rendered,
                source_label="GD 備援（逐行原文）",
                is_verbatim=False,
                raw_source="GD",
                match_score=0.0,
                track_summary=f"{orig_artist} - {title}".strip(" -"),
                censor_count=count_censored_tokens(raw_lrc),
                uncensored_from="",
                short_source="GD",
                raw_lyrics=None,
                raw_text=raw_lrc,
            )
            return fb, [fb]

    return None, []
