"""Accurate song matching, variant guarding, and quality/size ranking."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

from .models import GDTrack

_TRAD_TO_SIMP = str.maketrans(
    {
        "羣": "群",
        "臺": "台",
        "為": "为",
        "與": "与",
        "體": "体",
        "音": "音",
        "樂": "乐",
        "專": "专",
        "輯": "辑",
        "無": "无",
        "損": "损",
        "歌": "歌",
        "詞": "词",
        "愛": "爱",
        "國": "国",
        "語": "语",
        "華": "华",
        "這": "这",
        "個": "个",
        "們": "们",
        "說": "说",
        "聽": "听",
        "見": "见",
        "來": "来",
        "時": "时",
        "動": "动",
        "經": "经",
        "夢": "梦",
        "風": "风",
        "雲": "云",
        "聲": "声",
        "讓": "让",
        "開": "开",
        "關": "关",
        "點": "点",
        "對": "对",
        "錯": "错",
        "學": "学",
        "長": "长",
        "門": "门",
        "間": "间",
        "東": "东",
        "車": "车",
        "馬": "马",
        "鳥": "鸟",
        "魚": "鱼",
        "龍": "龙",
        "飛": "飞",
        "氣": "气",
        "電": "电",
        "話": "话",
        "畫": "画",
        "書": "书",
        "寫": "写",
        "買": "买",
        "賣": "卖",
        "紅": "红",
        "藍": "蓝",
        "綠": "绿",
        "黃": "黄",
        "淚": "泪",
        "現": "现",
        "場": "场",
        "實": "实",
        "轉": "转",
        "變": "变",
        "戀": "恋",
        "傷": "伤",
        "獨": "独",
        "純": "纯",
        "後": "后",
        "裡": "里",
        "發": "发",
        "會": "会",
        "翻": "翻",
        "演": "演",
        "歲": "岁",
        "還": "还",
        "邊": "边",
        "過": "过",
        "進": "进",
        "選": "选",
        "連": "连",
        "遠": "远",
        "難": "难",
        "離": "离",
        "誰": "谁",
        "總": "总",
        "從": "从",
        "應": "应",
        "該": "该",
        "當": "当",
        "樣": "样",
        "萬": "万",
        "億": "亿",
        "雙": "双",
        "單": "单",
        "曲": "曲",
        "版": "版",
    }
)

_ASCII_VARIANTS = (
    "remix",
    "live",
    "cover",
    "instrumental",
    "inst",
    "karaoke",
    "dj",
    "piano",
    "acoustic",
    "demo",
    "sped up",
    "slowed",
    "8d",
    "mashup",
    "medley",
    "dome live",
    "off vocal",
    "nightcore",
)

_CJK_VARIANTS = (
    "伴奏",
    "纯音乐",
    "翻唱",
    "翻自",
    "现场",
    "演唱会",
)

_ASCII_VARIANT_PATTERNS = {
    tok: re.compile(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])")
    for tok in _ASCII_VARIANTS
}

_BRACKET_RE = re.compile(r"\s*[\(\[（【]([^\)\]）】]+)[\)\]）】]")
_BENIGN_WORDS = {
    "explicit",
    "clean",
    "explicit version",
    "clean version",
    "single version",
    "album version",
    "original",
    "original version",
    "remaster",
    "remastered",
    "radio edit",
    "bonus track",
    "完整版",
    "正式版",
    "原版",
    "专辑版",
    "单曲版",
    "数字专辑",
}

SOURCE_QUALITY_PRIORITY: dict[str, int] = {
    "qobuz": 50,
    "tidal": 45,
    "joox": 35,
    "tencent": 35,
    "apple": 30,
    "netease": 25,
    "kuwo": 20,
    "spotify": 15,
    "ytmusic": 10,
    "bilibili": 5,
}


def source_quality_priority(source: str) -> int:
    """Return high-res tie-breaker priority for a GD source (Qobuz > Tidal > JOOX/QQ > NetEase)."""
    base = str(source or "").strip().lower()
    if base.endswith("_album"):
        base = base[:-6]
    return SOURCE_QUALITY_PRIORITY.get(base, 0)


def normalize_text(text: str) -> str:
    """Normalize text with NFKC, lowercase, CJK variant folding, and collapsed whitespace."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).lower().translate(_TRAD_TO_SIMP)
    return re.sub(r"\s+", " ", norm).strip()


def normalize_compact(text: str) -> str:
    """Strip whitespace and punctuation so 'star boy' and 'Starboy' match identically."""
    norm = normalize_text(text)
    return re.sub(r"[^\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", "", norm)


def detect_variant_tokens(text: str) -> set[str]:
    """Identify remix/live/cover/instrumental variant keywords in normalized text."""
    norm = normalize_text(text)
    if not norm:
        return set()
    found: set[str] = set()
    for tok, pat in _ASCII_VARIANT_PATTERNS.items():
        if pat.search(norm):
            found.add(tok)
    for tok in _CJK_VARIANTS:
        if tok in norm:
            found.add(tok)
    if "dome live" in found:
        found.add("live")
    if "off vocal" in found or "karaoke" in found:
        found.add("instrumental")
    if "伴奏" in found or "纯音乐" in found:
        found.add("instrumental")
    if "翻唱" in found or "翻自" in found:
        found.add("cover")
    if "现场" in found or "演唱会" in found:
        found.add("live")
    return found


def strip_benign_edition(title: str) -> str:
    """Remove benign edition tags like (Explicit) while preserving meaningful variant tags like (Remix)."""
    norm = normalize_text(title)

    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if detect_variant_tokens(inner):
            return match.group(0)
        parts = [p.strip() for p in re.split(r"[|/,&]", inner) if p.strip()]
        if parts and all(
            p in _BENIGN_WORDS or re.fullmatch(r"(?:19|20)\d{2}\s*remaster(?:ed)?", p)
            for p in parts
        ):
            return ""
        return match.group(0)

    cleaned = _BRACKET_RE.sub(_repl, norm)
    return re.sub(r"\s+", " ", cleaned).strip()


def _sim_ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def _title_similarity(query_title: str, candidate_title: str) -> float:
    q_norm = strip_benign_edition(query_title)
    c_norm = strip_benign_edition(candidate_title)
    q_compact = normalize_compact(q_norm)
    c_compact = normalize_compact(c_norm)
    if not q_compact or not c_compact:
        return 0.0
    if q_compact == c_compact:
        return 100.0

    seq = max(_sim_ratio(q_norm, c_norm), _sim_ratio(q_compact, c_compact)) * 100.0
    if q_compact in c_compact:
        len_ratio = len(q_compact) / len(c_compact)
        return max(seq, 72.0 + 25.0 * len_ratio)
    if c_compact in q_compact:
        len_ratio = len(c_compact) / len(q_compact)
        return max(seq, 68.0 + 28.0 * len_ratio)
    return seq


def _artist_similarity(expected_artist: str, candidate_artists: list[str]) -> float:
    exp_compact = normalize_compact(expected_artist)
    if not exp_compact or not candidate_artists:
        return 0.0
    best = 0.0
    joined = normalize_compact(" ".join(candidate_artists))
    if exp_compact == joined:
        return 100.0

    exp_parts = {
        normalize_compact(p)
        for p in re.split(r"[,/&、]+", expected_artist)
        if normalize_compact(p)
    }
    cand_parts = {
        normalize_compact(p)
        for art in candidate_artists
        for p in re.split(r"[,/&、]+", art)
        if normalize_compact(p)
    }
    if exp_parts and cand_parts and exp_parts == cand_parts:
        return 100.0
    if exp_parts and cand_parts:
        overlap = exp_parts & cand_parts
        if overlap:
            ratio = len(overlap) / max(len(exp_parts), len(cand_parts))
            best = max(best, 80.0 + 20.0 * ratio)

    for art in candidate_artists:
        art_c = normalize_compact(art)
        if not art_c:
            continue
        if exp_compact == art_c:
            return 100.0
        if exp_compact in art_c or art_c in exp_compact:
            best = max(best, 88.0)
        best = max(best, _sim_ratio(exp_compact, art_c) * 100.0)
    return best


def score_gd_candidate(
    query: str,
    track: GDTrack,
    expected_artist: str | None = None,
    expected_title: str | None = None,
) -> tuple[float, bool]:
    """Score how closely a GDTrack matches the user's intended song and flag unrequested variants."""
    title_target = expected_title or query
    title_score = _title_similarity(title_target, track.name)

    if expected_artist:
        artist_score = _artist_similarity(expected_artist, track.artists)
        score = title_score * 0.65 + artist_score * 0.35
    else:
        q_compact = normalize_compact(query)
        artist_bonus = 0.0
        for art in track.artists:
            art_c = normalize_compact(art)
            if art_c and len(art_c) >= 2 and art_c in q_compact:
                artist_bonus = 12.0
                break
        score = title_score + artist_bonus

    query_variants = detect_variant_tokens(f"{query} {expected_title or ''}")
    cand_variants = detect_variant_tokens(f"{track.name} {track.album}")
    unexpected_variants = cand_variants - query_variants
    penalized = bool(unexpected_variants)
    if penalized:
        score -= 40.0

    if not penalized and normalize_compact(strip_benign_edition(track.name)) == normalize_compact(title_target):
        score += 5.0

    return round(score, 2), penalized


def _artists_overlap(a: GDTrack, b: GDTrack) -> bool:
    a_set = {normalize_compact(x) for x in a.artists if normalize_compact(x)}
    b_set = {normalize_compact(x) for x in b.artists if normalize_compact(x)}
    if not a_set or not b_set:
        return True
    if a_set & b_set:
        return True
    for x in a_set:
        for y in b_set:
            if (x in y or y in x) and min(len(x), len(y)) >= 2:
                return True
            if _sim_ratio(x, y) >= 0.85:
                return True
    return False


def is_same_song(a: GDTrack, b: GDTrack) -> bool:
    """Verify two GDTrack items represent the exact same song/version across sources."""
    a_core = strip_benign_edition(a.name)
    b_core = strip_benign_edition(b.name)
    a_compact = normalize_compact(a_core)
    b_compact = normalize_compact(b_core)
    if not a_compact or not b_compact:
        return False

    if a_compact != b_compact and _sim_ratio(a_compact, b_compact) < 0.85:
        return False

    if not _artists_overlap(a, b):
        return False

    if detect_variant_tokens(a.name) != detect_variant_tokens(b.name):
        return False

    if (
        a.quality
        and b.quality
        and a.quality.duration_sec is not None
        and b.quality.duration_sec is not None
        and abs(a.quality.duration_sec - b.quality.duration_sec) > 5.0
    ):
        return False

    return True


def select_best_audio_candidate(candidates: list[GDTrack], strict_24bit: bool) -> GDTrack | None:
    """Pick the highest-quality, then top-source-priority, then largest-file candidate."""
    valid = [c for c in candidates if c.audio_url and c.quality is not None]
    if strict_24bit:
        valid = [c for c in valid if c.quality is not None and c.quality.is_24bit_lossless]
    if not valid:
        return None

    def _rank_key(track: GDTrack) -> tuple[int, int, int, int, int]:
        q = track.quality
        assert q is not None
        tier = 2 if q.is_24bit_lossless else (1 if q.is_flac else 0)
        return (
            tier,
            q.sample_rate_hz or 0,
            source_quality_priority(track.source),
            q.total_bytes or 0,
            q.reported_br or 0,
        )

    return max(valid, key=_rank_key)
