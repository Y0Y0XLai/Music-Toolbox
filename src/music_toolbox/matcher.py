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
        "爲": "为",
        "與": "与",
        "體": "体",
        "樂": "乐",
        "楽": "乐",
        "專": "专",
        "輯": "辑",
        "無": "无",
        "損": "损",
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
        "涙": "泪",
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
        "裏": "里",
        "發": "发",
        "髮": "发",
        "會": "会",
        "歲": "岁",
        "還": "还",
        "邊": "边",
        "辺": "边",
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
        "倫": "伦",
        "傑": "杰",
        "靜": "静",
        "軒": "轩",
        "藝": "艺",
        "興": "兴",
        "偉": "伟",
        "濱": "滨",
        "櫻": "樱",
        "桜": "樱",
        "澤": "泽",
        "沢": "泽",
        "廣": "广",
        "広": "广",
        "駅": "站",
        "響": "响",
        "陽": "阳",
        "陰": "阴",
        "銀": "银",
        "鐵": "铁",
        "鉄": "铁",
        "鐘": "钟",
        "鏡": "镜",
        "鎖": "锁",
        "鍵": "键",
        "錄": "录",
        "葉": "叶",
        "蓮": "莲",
        "蘇": "苏",
        "蘭": "兰",
        "螢": "萤",
        "觀": "观",
        "視": "视",
        "覺": "觉",
        "親": "亲",
        "認": "认",
        "記": "记",
        "許": "许",
        "詩": "诗",
        "誠": "诚",
        "調": "调",
        "談": "谈",
        "請": "请",
        "謝": "谢",
        "證": "证",
        "識": "识",
        "譜": "谱",
        "譯": "译",
        "護": "护",
        "讀": "读",
        "讚": "赞",
        "貴": "贵",
        "費": "费",
        "賞": "赏",
        "質": "质",
        "贈": "赠",
        "贏": "赢",
        "趙": "赵",
        "跡": "迹",
        "躍": "跃",
        "輪": "轮",
        "輕": "轻",
        "輝": "辉",
        "輸": "输",
        "達": "达",
        "遙": "遥",
        "遲": "迟",
        "遺": "遗",
        "鄰": "邻",
        "鄭": "郑",
        "鄧": "邓",
        "醫": "医",
        "釋": "释",
        "裝": "装",
        "複": "复",
        "懷": "怀",
        "憶": "忆",
        "戲": "戏",
        "戰": "战",
        "擁": "拥",
        "擇": "择",
        "擊": "击",
        "斷": "断",
        "舊": "旧",
        "晝": "昼",
        "曉": "晓",
        "曆": "历",
        "歷": "历",
        "機": "机",
        "殺": "杀",
        "雜": "杂",
        "權": "权",
        "條": "条",
        "楊": "杨",
        "極": "极",
        "楓": "枫",
        "業": "业",
        "榮": "荣",
        "樓": "楼",
        "標": "标",
        "樹": "树",
        "橋": "桥",
        "橫": "横",
        "歡": "欢",
        "歐": "欧",
        "歸": "归",
        "殘": "残",
        "溫": "温",
        "滅": "灭",
        "淨": "净",
        "測": "测",
        "滿": "满",
        "漢": "汉",
        "漲": "涨",
        "漸": "渐",
        "潔": "洁",
        "潛": "潜",
        "潤": "润",
        "濃": "浓",
        "濟": "济",
        "濤": "涛",
        "灣": "湾",
        "烏": "乌",
        "煙": "烟",
        "煩": "烦",
        "熱": "热",
        "燈": "灯",
        "燒": "烧",
        "燦": "灿",
        "燭": "烛",
        "爛": "烂",
        "爭": "争",
        "爾": "尔",
        "牆": "墙",
        "牽": "牵",
        "獲": "获",
        "獵": "猎",
        "獸": "兽",
        "獻": "献",
        "環": "环",
        "瓊": "琼",
        "產": "产",
        "畢": "毕",
        "異": "异",
        "疊": "叠",
        "瘋": "疯",
        "癡": "痴",
        "療": "疗",
        "盜": "盗",
        "盡": "尽",
        "監": "监",
        "盤": "盘",
        "眾": "众",
        "確": "确",
        "碼": "码",
        "禮": "礼",
        "禱": "祷",
        "種": "种",
        "稱": "称",
        "積": "积",
        "穩": "稳",
        "窮": "穷",
        "競": "竞",
        "筆": "笔",
        "節": "节",
        "範": "范",
        "築": "筑",
        "簡": "简",
        "簽": "签",
        "籃": "篮",
        "紙": "纸",
        "級": "级",
        "紛": "纷",
        "細": "细",
        "紹": "绍",
        "終": "终",
        "組": "组",
        "結": "结",
        "絕": "绝",
        "絡": "络",
        "給": "给",
        "統": "统",
        "絲": "丝",
        "維": "维",
        "綿": "绵",
        "緊": "紧",
        "緒": "绪",
        "線": "线",
        "緣": "缘",
        "編": "编",
        "緩": "缓",
        "練": "练",
        "縣": "县",
        "縮": "缩",
        "績": "绩",
        "織": "织",
        "繞": "绕",
        "繪": "绘",
        "繼": "继",
        "續": "续",
        "纏": "缠",
        "纖": "纤",
        "網": "网",
        "羅": "罗",
        "義": "义",
        "習": "习",
        "聖": "圣",
        "聞": "闻",
        "聯": "联",
        "聰": "聪",
        "職": "职",
        "勝": "胜",
        "脫": "脱",
        "臉": "脸",
        "臨": "临",
        "舉": "举",
        "艱": "艰",
        "豔": "艳",
        "蒼": "苍",
        "蓋": "盖",
        "藥": "药",
        "處": "处",
        "虛": "虚",
        "號": "号",
        "衛": "卫",
        "補": "补",
        "製": "制",
        "規": "规",
        "觸": "触",
        "訴": "诉",
        "評": "评",
        "詳": "详",
        "誕": "诞",
        "諒": "谅",
        "諧": "谐",
        "諾": "诺",
        "謠": "谣",
        "謹": "谨",
        "豐": "丰",
        "貓": "猫",
        "隻": "只",
        "霧": "雾",
        "靈": "灵",
        "韓": "韩",
        "韻": "韵",
        "頁": "页",
        "頂": "顶",
        "項": "项",
        "順": "顺",
        "須": "须",
        "預": "预",
        "領": "领",
        "頭": "头",
        "頻": "频",
        "顆": "颗",
        "題": "题",
        "額": "额",
        "顏": "颜",
        "願": "愿",
        "類": "类",
        "顧": "顾",
        "顯": "显",
        "飄": "飘",
        "飲": "饮",
        "飯": "饭",
        "飾": "饰",
        "養": "养",
        "餘": "余",
        "館": "馆",
        "馳": "驰",
        "驅": "驱",
        "驕": "骄",
        "驗": "验",
        "驚": "惊",
        "鬆": "松",
        "鬥": "斗",
        "鬧": "闹",
        "鬱": "郁",
        "鮮": "鲜",
        "鯨": "鲸",
        "鳳": "凤",
        "鳴": "鸣",
        "鴉": "鸦",
        "鴻": "鸿",
        "鴿": "鸽",
        "鶴": "鹤",
        "鷹": "鹰",
        "麗": "丽",
        "麥": "麦",
        "麵": "面",
        "齊": "齐",
        "齒": "齿",
        "齡": "龄",
        "龐": "庞",
        "龜": "龟",
    }
)


def normalize_trad_to_simp(text: str) -> str:
    """Translate common Traditional Chinese / Japanese shinjitai variants to Simplified Chinese for alignment."""
    return (text or "").translate(_TRAD_TO_SIMP)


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
_FEAT_PREFIX_RE = re.compile(r"^(?:feat\.?|ft\.?|featuring|with)\s+\S", re.IGNORECASE)
_TRAILING_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+(.+)$", re.IGNORECASE)
_ARTIST_SPLIT_RE = re.compile(r"[,/&、]+|\s+(?:feat\.?|ft\.?|featuring)\s+", re.IGNORECASE)
# CJK bootleg DJ uploaders (e.g. "DJ星澤", "DJ留白"); avoids false positives on Latin DJs like "DJ Okawari" / "DJ Snake"
_DJ_CJK_ARTIST_RE = re.compile(r"(?<![a-z0-9])dj[\s._-]*[\u4e00-\u9fff]", re.IGNORECASE)
_HAS_CJK_KANA_HANGUL_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_GENERIC_ALBUM_WORD_RE = re.compile(
    r"(?<![a-z0-9])(?:single|e\.?p\.?|hits|best\s+of|greatest\s+hits|vol\.?\s*\d*|"
    r"compilation|collection|anison|anime\s+(?:hits|songs|covers?|box)|"
    r"cover(?:s)?|karaoke|tiktok|douyin|various\s+artists)(?![a-z0-9])"
)
_GENERIC_ALBUM_EXACT = frozenset(
    {
        "single",
        "ep",
        "album",
        "ost",
        "soundtrack",
        "hits",
        "best",
        "greatest",
        "greatesthits",
        "various",
        "variousartists",
        "collection",
        "compilation",
        "covers",
        "cover",
        "karaoke",
        "instrumental",
        "remix",
        "remixes",
        "anison",
        "anisonbox",
    }
)
_GENERIC_ALBUM_CJK = (
    "热门",
    "热歌",
    "合集",
    "精选",
    "抖音",
    "网红",
    "翻唱",
    "伴奏",
    "神曲",
    "金曲",
    "排行榜",
    "动漫",
    "动画",
    "单曲",
)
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
    "deluxe",
    "deluxe edition",
    "standard edition",
    "special edition",
    "hi-res",
    "master",
    "radio edit",
    "bonus track",
    "完整版",
    "正式版",
    "原版",
    "专辑版",
    "单曲版",
    "数字专辑",
    "数字单曲",
    "标准版",
    "豪华版",
    "典藏版",
    "重制版",
    "母带",
    "无损",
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


def _normalize_compact_raw_script(text: str) -> str:
    """Compact-normalize text (NFKC + lowercase + strip punctuation) while preserving Trad/Simp/JP Kanji script."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[^\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", "", norm)


def _strip_benign_edition_core(title: str, *, fold_cjk: bool) -> str:
    if not title:
        return ""
    if fold_cjk:
        norm = normalize_text(title)
    else:
        norm = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", title).lower()).strip()

    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        inner_folded = normalize_text(inner)
        if detect_variant_tokens(inner_folded):
            return match.group(0)
        if _FEAT_PREFIX_RE.match(inner_folded):
            return ""
        parts = [p.strip() for p in re.split(r"[|/,&]", inner_folded) if p.strip()]
        if parts and all(
            p in _BENIGN_WORDS or re.fullmatch(r"(?:19|20)\d{2}\s*remaster(?:ed)?", p)
            for p in parts
        ):
            return ""
        return match.group(0)

    cleaned = _BRACKET_RE.sub(_repl, norm)
    m_trail = _TRAILING_FEAT_RE.search(cleaned)
    if m_trail and not detect_variant_tokens(m_trail.group(1)):
        cleaned = cleaned[: m_trail.start()]
    return re.sub(r"\s+", " ", cleaned).strip()


def strip_benign_edition(title: str) -> str:
    """Remove benign edition/featuring tags like (Explicit)/(feat. X) while preserving variant tags like (Remix)."""
    return _strip_benign_edition_core(title, fold_cjk=True)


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
    if any(_DJ_CJK_ARTIST_RE.search(unicodedata.normalize("NFKC", art)) for art in track.artists):
        if "dj" not in query_variants and not (
            expected_artist and "dj" in detect_variant_tokens(expected_artist)
        ):
            cand_variants.add("dj")
    unexpected_variants = cand_variants - query_variants
    penalized = bool(unexpected_variants)
    if penalized:
        score -= 40.0

    if not penalized and normalize_compact(strip_benign_edition(track.name)) == normalize_compact(title_target):
        score += 5.0
        # Slight tie-breaker when raw script matches user query verbatim (e.g. JP '恋愛' over localized cover '戀愛')
        if _normalize_compact_raw_script(
            _strip_benign_edition_core(track.name, fold_cjk=False)
        ) == _normalize_compact_raw_script(_strip_benign_edition_core(title_target, fold_cjk=False)):
            score += 0.5

    return round(score, 2), penalized


def _artist_tokens(artists: list[str]) -> set[str]:
    tokens: set[str] = set()
    for raw in artists:
        full = normalize_compact(raw)
        if full:
            tokens.add(full)
        # Split bracketed aliases such as "周杰伦 (Jay Chou)" or "YOASOBI（ヨアソビ）"
        norm = normalize_text(raw)
        for m in _BRACKET_RE.finditer(norm):
            inner = normalize_compact(m.group(1))
            if inner:
                tokens.add(inner)
        outer = _BRACKET_RE.sub(" ", norm)
        for part in _ARTIST_SPLIT_RE.split(outer):
            tok = normalize_compact(part)
            if tok:
                tokens.add(tok)
    return tokens


def _artists_overlap(a: GDTrack, b: GDTrack) -> bool:
    a_set = _artist_tokens(a.artists)
    b_set = _artist_tokens(b.artists)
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


def _is_cross_script_album_match(a: GDTrack, b: GDTrack, title_compact: str) -> bool:
    """Pair romanized vs native-script artist counterparts (e.g. MIREI vs 當山みれい) sharing a distinct studio album."""
    a_artists_str = " ".join(a.artists).strip()
    b_artists_str = " ".join(b.artists).strip()
    if not a_artists_str or not b_artists_str:
        return False
    a_has_cjk = bool(_HAS_CJK_KANA_HANGUL_RE.search(a_artists_str))
    b_has_cjk = bool(_HAS_CJK_KANA_HANGUL_RE.search(b_artists_str))
    if a_has_cjk == b_has_cjk:
        return False

    a_alb_norm = strip_benign_edition(a.album)
    b_alb_norm = strip_benign_edition(b.album)
    a_alb = normalize_compact(a_alb_norm)
    b_alb = normalize_compact(b_alb_norm)
    if not a_alb or a_alb != b_alb or len(a_alb) < 3:
        return False
    if a_alb == title_compact:
        return False
    if a_alb in _GENERIC_ALBUM_EXACT:
        return False
    if _GENERIC_ALBUM_WORD_RE.search(a_alb_norm):
        return False
    if any(tok in a_alb_norm for tok in _GENERIC_ALBUM_CJK):
        return False
    if detect_variant_tokens(a.album) or detect_variant_tokens(b.album):
        return False
    return True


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
        if a_compact != b_compact or not _is_cross_script_album_match(a, b, a_compact):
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


def audio_quality_rank(track: GDTrack) -> tuple[int, int, int, int, int]:
    """Return comparable quality tuple: (tier 24b>FLAC>lossy, sample_rate, source_priority, bytes, reported_br)."""
    q = track.quality
    if not track.audio_url or q is None:
        return (-1, 0, 0, 0, 0)
    tier = 2 if q.is_24bit_lossless else (1 if q.is_flac else 0)
    return (
        tier,
        q.sample_rate_hz or 0,
        source_quality_priority(track.source),
        q.total_bytes or 0,
        q.reported_br or 0,
    )


def select_best_audio_candidate(candidates: list[GDTrack], strict_24bit: bool) -> GDTrack | None:
    """Pick the highest-quality, then top-source-priority, then largest-file candidate."""
    valid = [c for c in candidates if c.audio_url and c.quality is not None]
    if strict_24bit:
        valid = [c for c in valid if c.quality is not None and c.quality.is_24bit_lossless]
    if not valid:
        return None
    return max(valid, key=audio_quality_rank)
