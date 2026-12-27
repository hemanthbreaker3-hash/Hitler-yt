"""Telegram /automation command: multi-channel caption-only anime detector & page auto-updater (v191).

Features:
- Admin-only /automation control panel with:
  * Unlimited Monitored Channels (Add, Verify Permissions, Paginate, Toggle, Replace, Remove, All ON/OFF)
  * Unlimited Manual Rules (Single or Bulk Add, Search, Paginate, Toggle, Partial/Full Replace, Delete, All ON/OFF/Clear)
- Strictly detects title, season, episode, and quality from CAPTION ONLY.
- Robustly handles underscores, dots, dashes, brackets, fancy Unicode fonts, diacritics, emojis,
  release tags ([SubsPlease], @channel), multi-line Season/Episode blocks, 2nd Season, Ep 12,
  fansub "Title - 12 (720p)", and qualities (240p..2160p/4K/FHD/HD/SD).
- Automatically creates/reuses watch short_code in db.files and inserts sorted
  quality-specific watch links ONLY into SxxExx groups inside db.catalog_pages.
- Reuses existing groups by (season, episode) tuple and prevents duplicate episode + quality entries.
- Monitors BOTH new channel posts and edited channel posts in background tasks without blocking.
- Sends HTML error/mismatch alerts to owner and all admins when parsing/matching/page lookup fails.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from cbgram import filters
from cbgram.enums import ChatMemberStatus, ParseMode
from app.utils.button_build import (
    build_button as InlineKeyboardButton,
    build_markup as InlineKeyboardMarkup,
)

logger = logging.getLogger(__name__)

# In-memory conversation state for /automation prompts (keyed by admin user_id)
_AWAITING_INPUT: dict[int, dict[str, Any]] = {}
# Per-slug locks to prevent race conditions when 480p/720p/1080p arrive simultaneously
_PAGE_LOCKS: dict[str, asyncio.Lock] = {}
# Keep references to background tasks so they are not garbage-collected
_BG_TASKS: set[asyncio.Task] = set()

_QUALITY_ORDER = {
    "240p": 240,
    "360p": 360,
    "480p": 480,
    "540p": 540,
    "720p": 720,
    "1080p": 1080,
    "1440p": 1440,
    "2160p": 2160,
    "4k": 2160,
}

_QUALITY_ALIAS = {
    "4k": "2160p",
    "uhd": "2160p",
    "fhd": "1080p",
    "hd": "720p",
    "sd": "480p",
}

# Technical tokens to strip (underscore-safe: uses lookarounds instead of \b!)
_TECH_TOKENS = (
    r"x264|x265|h\.?264|h\.?265|hevc|av1|vp9|xvid|divx|hi10p?|"
    r"web[\s\-_.]?dl|web[\s\-_.]?rip|webrip|blu[\s\-_.]?ray|bd[\s\-_.]?rip|br[\s\-_.]?rip|"
    r"hd[\s\-_.]?rip|dvd[\s\-_.]?rip|hdtv|remux|uncensored|censored|"
    r"nf|netflix|amzn|amazon|dsnp|disney\+?|cr|crunchyroll|hulu|max|atvp|jc|jio|hs|hotstar|"
    r"multi[\s\-_.]?audio|dual[\s\-_.]?audio|multi|dual|sub|dub|dubbed|subbed|"
    r"e[\s\-_.]?sub(?:s)?|m[\s\-_.]?sub(?:s)?|h[\s\-_.]?sub(?:s)?|soft[\s\-_.]?sub(?:s)?|hard[\s\-_.]?sub(?:s)?|"
    r"aac|ac3|eac3|e[\s\-_.]?ac3|ddp(?:\d\.\d)?|dd(?:\d\.\d)?|dts|atmos|opus|flac|mp3|"
    r"10[\s\-_.]?bit|8[\s\-_.]?bit|hdr10\+?|hdr|sdr|dv|dolby[\s\-_.]?vision|"
    r"proper|repack|internal|uncut|extended|remastered|batch|complete|v2|v3|"
    r"mkv|mp4|avi|webm|mov"
)
_TECH_STRIP_RE = re.compile(rf"(?<![a-z0-9])(?:{_TECH_TOKENS})(?![a-z0-9])", re.IGNORECASE)

_SIZE_LINE_RE = re.compile(
    r"(?:^\s*[\W_]*size\s*[:\-]?|\b\d+(?:\.\d+)?\s*(?:kb|mb|gb|tb)\b)",
    re.IGNORECASE,
)

# Underscore-safe Quality detector (matches _720p_, 720p10bit, [1080p], Quality: 4K, FHD, etc.)
_QUALITY_RE = re.compile(
    r"(?<![a-z0-9])(2160p|1440p|1080p|720p|540p|480p|360p|240p|4k|uhd|fhd|hd|sd)(?=(?:10|8)bit|[^0-9]|$)",
    re.IGNORECASE,
)

# Strict Season & Episode patterns (underscore-safe!)
# Order matters: most specific first.
_SE_PATTERNS = [
    # S02E12, S2_E12, S02.E12, S02 - E12, S02EP12, S2 Ep 12, S01E1122
    re.compile(
        r"(?<![a-z0-9])S(?P<season>\d{1,2})[\s\-_.]*(?:E|EP|Episode)[\s\-_.]*(?P<episode>\d{1,4})(?![0-9])",
        re.IGNORECASE,
    ),
    # 2nd Season - 12, 2nd Season Episode 12, 3rd Season Ep 05 (MUST precede Season X!)
    re.compile(
        r"(?<![a-z0-9])(?P<season>\d{1,2})(?:st|nd|rd|th)[\s\-_.]+Season(?:[\s\-_.:|]+(?:Ep(?:isode)?|E)[\s\-_.:]*|[\s\-_.:|]+)(?P<episode>\d{1,4})(?![0-9])",
        re.IGNORECASE,
    ),
    # Season 2 Ep 12, Season 02 Episode 12, Season 2 - 12 (never split "Season - 12" into S01E02!)
    re.compile(
        r"(?<![a-z0-9])Season[\s\-_.:]*(?P<season>\d{1,2})(?:[\s\-_.:|]*(?:Ep(?:isode)?|E)[\s\-_.:]*|[\s\-_.:|]+)(?P<episode>\d{1,4})(?![0-9])",
        re.IGNORECASE,
    ),
    # 02x12, 2x12 (avoid 1920x1080!)
    re.compile(
        r"(?<![a-z0-9])(?P<season>\d{1,2})x(?P<episode>\d{1,4})(?![0-9])",
        re.IGNORECASE,
    ),
    # S02 - 12 (explicit season + separator + episode number)
    re.compile(
        r"(?<![a-z0-9])S(?P<season>\d{1,2})\s*[-–—|:]\s*(?P<episode>\d{1,4})(?![0-9pPkK])",
        re.IGNORECASE,
    ),
]

# Episode-only fallback (uses rule fallback_season if configured, else defaults to Season 1)
_EP_ONLY_PATTERNS = [
    re.compile(r"(?<![a-z0-9])(?:Episode|Ep|E)[\s\-_.:]*(?P<episode>\d{1,4})(?![0-9pPkK])", re.IGNORECASE),
    # Fansub style: "Title - 12 (720p)" or "Title - 12 [720p]" or "Title - 12 720p"
    re.compile(r"\s[-–—]\s*(?P<episode>\d{1,4})(?=\s*(?:[\[\(]|v\d|\d{3,4}p|4k|x26[45]|web|blu|mkv|mp4|$))", re.IGNORECASE),
]

_SEASON_ONLY_RE = re.compile(
    r"(?<![a-z0-9])(?:Season[\s\-_.:]*|S)(?P<season>\d{1,2})(?![0-9a-z])"
    r"|(?<![a-z0-9])(?P<season2>\d{1,2})(?:st|nd|rd|th)[\s\-_.]+Season(?![0-9a-z])",
    re.IGNORECASE,
)

_LEADING_RELEASE_TAG_RE = re.compile(
    r"^\s*(?:[\[\(【「『][^\]\)】」』]{1,30}[\]\)】」』]\s*|@[A-Za-z0-9_]{3,}\s*)+",
    re.UNICODE,
)
_TRAILING_YEAR_RE = re.compile(r"[\s\-_.]*(?:\(\s*(?:19|20)\d{2}\s*\)|\[\s*(?:19|20)\d{2}\s*\]|(?:19|20)\d{2})\s*$")
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)
_GROUP_SE_RE = re.compile(r"^S(\d{1,2})[\s\-_.]*E(\d{1,4})$", re.IGNORECASE)
_LABEL_PREFIX_RE = re.compile(
    r"^\s*(?:title|name|anime|show|series|movie|file|filename)\s*[:\-]\s*",
    re.IGNORECASE,
)


def _get_page_lock(slug: str) -> asyncio.Lock:
    lock = _PAGE_LOCKS.get(slug)
    if lock is None:
        lock = asyncio.Lock()
        _PAGE_LOCKS[slug] = lock
    return lock


def _spawn_bg(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task


def _safe_short_label(text: str, limit: int = 16) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return (s[: limit - 1] + "…") if len(s) > limit else s


async def _safe_edit(message, text: str, reply_markup=None, parse_mode=ParseMode.HTML) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


def normalize_title(text: str) -> str:
    """Normalize an anime title strictly across all symbols, marks, diacritics, fancy fonts, and punctuation."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKD", str(text))
    # Remove combining diacritical marks
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower()
    # Replace ALL symbols, punctuation, brackets, emojis, underscores, dots with spaces
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = _TECH_STRIP_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _strip_leading_article(norm: str) -> str:
    return _LEADING_ARTICLE_RE.sub("", (norm or "").strip()).strip()


def extract_slug_from_page_link(url: str) -> Optional[str]:
    """Extract catalog page slug from a URL like https://site.com/title/the-ramparts-of-ice."""
    raw = str(url or "").strip()
    if not raw:
        return None
    if raw.startswith("/title/"):
        slug = raw[len("/title/"):].split("?")[0].split("#")[0].strip("/")
        return slug or None
    try:
        parsed = urlparse(raw)
        path = (parsed.path or "").strip("/")
        m = re.match(r"^title/([^/?#]+)$", path, re.IGNORECASE)
        if m:
            return m.group(1).strip()
        m2 = re.match(r"^(?:movies?|series|anime|show|page)/([^/?#]+)$", path, re.IGNORECASE)
        if m2:
            return m2.group(1).strip()
    except Exception:
        pass
    return None


def _clean_extracted_title(raw_title: str) -> str:
    s = str(raw_title or "").strip()
    if not s:
        return ""
    # Strip label prefixes like "Title: ..." / "Name: ..."
    s = _LABEL_PREFIX_RE.sub("", s)
    # Strip leading decorative emojis/bullets/symbols
    s = re.sub(r"^[\s🎬🎥📺🔥✨⭐•◆◇▶►➤▪▸►\-_|:]+", "", s)
    # Strip leading fansub / channel tags ONLY if something remains after them
    stripped = _LEADING_RELEASE_TAG_RE.sub("", s).strip()
    if stripped and normalize_title(stripped):
        s = stripped
    # Remove decorative brackets while keeping inner title words
    s = re.sub(r"[\[\]\(\)\{\}【】「」『』《》〈〉]+", " ", s)
    # Replace dots and underscores with spaces
    s = s.replace(".", " ").replace("_", " ")
    # Remove @usernames inside title line
    s = re.sub(r"@[A-Za-z0-9_]{3,}", " ", s)
    # Strip technical metadata tokens
    s = _TECH_STRIP_RE.sub(" ", s)
    # Strip trailing release year (e.g. "2025")
    s = _TRAILING_YEAR_RE.sub("", s)
    # Keep readable characters
    s = re.sub(r"[^\w\s'&:\-]", " ", s, flags=re.UNICODE)
    s = re.sub(r"[\-:\s|]+$", "", s)
    s = re.sub(r"^[\-:\s|]+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_season_number(raw: Any) -> tuple[Optional[int], bool]:
    """Parse a fallback season value like '2', 'S02', 'Season 2', or '0'/'none'/'clear' to clear.

    Returns (season_int_or_None, is_valid).
    """
    if raw is None:
        return None, False
    s = str(raw).strip()
    if not s:
        return None, False
    if s.lower() in ("0", "none", "clear", "off", "null", "remove", "-", "auto"):
        return None, True
    m = re.fullmatch(r"(?:(?:fallback|default)\s+)?(?:season[\s\-_.:]*|s)?0*(\d{1,2})", s, re.IGNORECASE)
    if not m:
        return None, False
    val = int(m.group(1))
    if 1 <= val <= 99:
        return val, True
    return None, False


def _find_se_in_line(line: str) -> tuple[Optional[int], Optional[int], Optional[re.Match]]:
    for pat in _SE_PATTERNS:
        m = pat.search(line)
        if m:
            s_val = int(m.group("season"))
            e_val = int(m.group("episode"))
            if 1 <= s_val <= 99 and 0 <= e_val <= 9999:
                return s_val, e_val, m
    return None, None, None


def _find_ep_only_in_line(line: str) -> tuple[Optional[int], Optional[re.Match]]:
    for idx, pat in enumerate(_EP_ONLY_PATTERNS):
        m = pat.search(line)
        if m:
            e_val = int(m.group("episode"))
            if idx == 0:
                # Explicit E/Ep/Episode prefix (e.g. E393, E480, E1122): allow all valid episode numbers
                if 0 <= e_val <= 9999:
                    return e_val, m
            else:
                # Bare fansub "- 12" pattern: guard against years & video resolutions
                if 0 <= e_val <= 999 and e_val not in (240, 360, 480, 540, 720):
                    return e_val, m
    return None, None


def _detect_quality(text: str) -> Optional[str]:
    m = _QUALITY_RE.search(text or "")
    if not m:
        return None
    raw_q = m.group(1).lower()
    return _QUALITY_ALIAS.get(raw_q, raw_q)


def parse_caption_media_info(caption: str) -> Optional[dict[str, Any]]:
    """Parse title, season, episode, and quality strictly from a Telegram CAPTION.

    Returns dict with keys: title, norm_title, season, episode, group_key, quality
    or None if required fields (title, season, episode, quality) are missing.
    """
    if not caption or not str(caption).strip():
        return None

    lines = [ln.strip() for ln in str(caption).splitlines() if ln.strip()]
    non_size_lines = [ln for ln in lines if not (_SIZE_LINE_RE.search(ln) and not _QUALITY_RE.search(ln))]
    if not non_size_lines:
        return None

    # 1. Try finding explicit Season + Episode on a single line
    season: Optional[int] = None
    season_explicit: bool = False
    episode: Optional[int] = None
    se_line_idx: Optional[int] = None
    se_match: Optional[re.Match] = None

    for idx, ln in enumerate(non_size_lines):
        s_val, e_val, m = _find_se_in_line(ln)
        if s_val is not None and e_val is not None:
            season, episode, se_line_idx, se_match = s_val, e_val, idx, m
            season_explicit = True
            break

    # 2. Fallback: Season on one line and Episode on another (multi-line captions)
    if episode is None:
        detected_season: Optional[int] = None
        for idx, ln in enumerate(non_size_lines):
            sm = _SEASON_ONLY_RE.search(ln)
            if sm and detected_season is None:
                s_str = sm.group("season") or sm.group("season2")
                if s_str and 1 <= int(s_str) <= 99:
                    detected_season = int(s_str)
            e_val, m = _find_ep_only_in_line(ln)
            if e_val is not None and episode is None:
                episode, se_line_idx, se_match = e_val, idx, m
        if episode is not None:
            if detected_season is not None:
                season = detected_season
                season_explicit = True
            else:
                season = 1
                season_explicit = False

    if season is None or episode is None or se_line_idx is None or se_match is None:
        return None

    # 3. Detect quality from the SE line first, then full caption (or mark AUTO for file-size ranking)
    quality = _detect_quality(non_size_lines[se_line_idx]) or _detect_quality(caption)
    quality_inferred = False
    if not quality:
        quality = "AUTO"
        quality_inferred = True

    # 4. Extract title:
    #    a) Text BEFORE the SE marker on the same line
    #    b) If empty (e.g. "Season: 02 | Episode: 12" or "S02E12 - Title 720p"), check AFTER marker or previous line
    cand_line = non_size_lines[se_line_idx]
    before_text = cand_line[: se_match.start()]
    after_text = cand_line[se_match.end():]
    raw_title = _clean_extracted_title(before_text)

    if not normalize_title(raw_title):
        # Try previous non-size, non-label-only line (multi-line format)
        for p_idx in range(se_line_idx - 1, -1, -1):
            prev_ln = non_size_lines[p_idx]
            if re.match(r"^\s*[\W_]*(?:season|episode|ep|quality|audio|sub|size|language|codec)\b", prev_ln, re.IGNORECASE):
                continue
            cand_prev = _clean_extracted_title(prev_ln)
            if normalize_title(cand_prev):
                raw_title = cand_prev
                break

    if not normalize_title(raw_title):
        # Try text AFTER the SE marker (e.g. "S02E12 - The Ramparts of Ice 720p.mkv")
        # Stop before quality token if present
        qm = _QUALITY_RE.search(after_text)
        after_trimmed = after_text[: qm.start()] if qm else after_text
        cand_after = _clean_extracted_title(after_trimmed)
        if normalize_title(cand_after):
            raw_title = cand_after

    # Clean trailing season hint accidentally left in title (e.g. "The Ramparts of Ice S2")
    raw_title = re.sub(r"[\s\-_.]*(?:S\d{1,2}|Season\s*\d{1,2}|\d{1,2}(?:st|nd|rd|th)\s+Season)\s*$", "", raw_title, flags=re.IGNORECASE).strip()

    norm_title = normalize_title(raw_title)
    if not norm_title:
        return None

    return {
        "title": raw_title,
        "norm_title": norm_title,
        "season": season,
        "season_explicit": season_explicit,
        "episode": episode,
        "group_key": f"S{season:02d}E{episode:02d}",
        "quality": quality,
        "quality_inferred": quality_inferred,
    }




def _assign_qualities_by_size(btns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Auto-assign quality labels for buttons without explicit quality using file_size ascending.

    - 3 files: smallest -> 480p, middle -> 720p, largest -> 1080p
    - 2 files: smaller -> 480p (if <65% of larger) or 720p, larger -> 1080p
    - 4+ files: ascending across 480p, 720p, 1080p, 1440p, 2160p
    - 1 file: rough estimate (<250MB -> 480p, >=900MB -> 1080p, else 720p) until more arrive
    """
    auto_btns = [b for b in btns if b.get("auto_size")]
    if not auto_btns:
        return btns
    # Sort ascending by integer file_size
    auto_btns.sort(key=lambda b: int(b.get("file_size") or 0))
    n = len(auto_btns)
    if n == 1:
        sz = int(auto_btns[0].get("file_size") or 0)
        if 0 < sz <= 250 * 1024 * 1024:
            auto_btns[0]["name"] = "480p"
        elif sz >= 900 * 1024 * 1024:
            auto_btns[0]["name"] = "1080p"
        else:
            auto_btns[0]["name"] = "720p"
    elif n == 2:
        lo = int(auto_btns[0].get("file_size") or 0)
        hi = int(auto_btns[1].get("file_size") or 0)
        if hi > 0 and lo > 0 and lo < hi * 0.65:
            auto_btns[0]["name"] = "480p"
        else:
            auto_btns[0]["name"] = "720p"
        auto_btns[1]["name"] = "1080p"
    elif n == 3:
        auto_btns[0]["name"] = "480p"
        auto_btns[1]["name"] = "720p"
        auto_btns[2]["name"] = "1080p"
    else:
        ladder = ["480p", "720p", "1080p", "1440p", "2160p"]
        for i, b in enumerate(auto_btns):
            idx = min(len(ladder) - 1, round(i * (len(ladder) - 1) / max(1, n - 1)))
            b["name"] = ladder[idx]
    return btns


REQUIRED_AUTOUPDATE_QUALITIES = ("480p", "720p", "1080p")


def has_all_autoupdate_qualities(buttons: list[dict[str, Any]]) -> bool:
    """Return True when a group contains all three required qualities: 480p, 720p, and 1080p."""
    found = set()
    for b in (buttons or []):
        if not isinstance(b, dict):
            continue
        nm = str(b.get("name") or b.get("text") or "").strip().lower()
        for q in REQUIRED_AUTOUPDATE_QUALITIES:
            if re.search(rf"(?<![0-9]){re.escape(q)}(?![0-9a-z])", nm):
                found.add(q)
    return all(q in found for q in REQUIRED_AUTOUPDATE_QUALITIES)


def _quality_sort_key(btn: dict[str, Any]) -> tuple[int, str]:
    nm = str(btn.get("name") or "").strip().lower()
    for q, rank in _QUALITY_ORDER.items():
        if re.search(rf"(?<![0-9]){re.escape(q)}(?![0-9a-z])", nm):
            return (rank, nm)
    return (9999, nm)


def _parse_group_se(name: str) -> Optional[tuple[int, int]]:
    m = _GROUP_SE_RE.match(str(name or "").strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def _group_sort_key(g: dict[str, Any]) -> tuple[int, int, int, str]:
    nm = str(g.get("name") or "").strip()
    se = _parse_group_se(nm)
    if se is not None:
        return (0, se[0], se[1], nm)
    return (1, 999, 999, nm.lower())


def match_rule_for_parsed(parsed: dict[str, Any], rules: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Match caption title to manual rule strictly across symbols, marks, leading articles, and shortened prefixes.

    Examples when manual rule is 'The Ramparts of Ice':
    - 'The Ramparts of Ice'      -> MATCH (exact)
    - 'Ramparts of Ice'          -> MATCH (article-stripped)
    - 'The Ramparts'             -> MATCH (shortened prefix)
    - '【The_Ramparts.of-Ice!】' -> MATCH (symbols/marks ignored)
    """
    cap_norm = parsed.get("norm_title") or ""
    if not cap_norm or not rules:
        return None
    cap_core = _strip_leading_article(cap_norm)
    cap_tokens = cap_core.split() if cap_core else []

    best_rule = None
    best_score = 0

    for rule in rules:
        if not rule.get("enabled", True):
            continue
        r_norm = rule.get("norm_name") or normalize_title(rule.get("name") or "")
        if not r_norm:
            continue
        r_core = _strip_leading_article(r_norm)
        r_tokens = r_core.split() if r_core else []
        score = 0

        # 1. Exact normalized match
        if r_norm == cap_norm:
            score = 1000 + len(r_norm)
        # 2. Exact match ignoring leading article ("The Ramparts of Ice" == "Ramparts of Ice")
        elif r_core and cap_core and r_core == cap_core:
            score = 900 + len(r_core)
        # 3. Rule core appears as exact word sequence inside caption
        elif r_core and len(r_core) >= 3 and re.search(rf"(?:^|\s){re.escape(r_core)}(?:\s|$)", cap_core):
            score = 800 + len(r_core)
        # 4. Shortened caption title matches start of rule ("The Ramparts" -> "The Ramparts of Ice")
        elif (
            cap_core
            and len(cap_core) >= 5
            and r_core
            and len(cap_tokens) >= 1
            and r_core.startswith(cap_core)
            and (len(r_core) == len(cap_core) or r_core[len(cap_core):len(cap_core) + 1] == " ")
        ):
            score = 700 + len(cap_core)
        # 5. All caption tokens appear in rule tokens (require 2+ tokens OR 1 token >= 6 chars to avoid false positives)
        elif (
            len(r_tokens) >= 1
            and (len(cap_tokens) >= 2 or (len(cap_tokens) == 1 and len(cap_tokens[0]) >= 6))
            and all(tok in r_tokens for tok in cap_tokens)
        ):
            score = 600 + len(" ".join(cap_tokens))

        if score > best_score:
            best_score = score
            best_rule = rule

    return best_rule


def parse_manual_rule_entries(raw: str) -> list[tuple[str, str, Optional[int]]]:
    """Parse 1 or UNLIMITED (Name, Page Link, Optional Fallback Season) tuples from admin message."""
    text = (raw or "").strip()
    if not text:
        return []

    entries: list[tuple[str, str, Optional[int]]] = []
    name_matches = list(re.finditer(r"^\s*name\s*[:\-]\s*(.+)$", text, re.IGNORECASE | re.MULTILINE))
    if name_matches:
        for idx, nm in enumerate(name_matches):
            start = nm.end()
            end = name_matches[idx + 1].start() if idx + 1 < len(name_matches) else len(text)
            chunk = text[start:end]
            lm = re.search(r"^\s*(?:page\s*link|link|url)\s*[:\-]\s*(\S+)\s*$", chunk, re.IGNORECASE | re.MULTILINE)
            if lm:
                sm = re.search(
                    r"^\s*(?:(?:fallback|default)\s*)?season\s*[:\-]\s*(.+?)\s*$",
                    chunk,
                    re.IGNORECASE | re.MULTILINE,
                )
                fb_season: Optional[int] = None
                if sm:
                    s_val, s_ok = parse_season_number(sm.group(1))
                    if s_ok:
                        fb_season = s_val
                entries.append((nm.group(1).strip(), lm.group(1).strip(), fb_season))
        if entries:
            return entries

    for line in text.splitlines():
        ln = line.strip()
        if not ln or "|" not in ln:
            continue
        parts = [p.strip() for p in ln.split("|")]
        if len(parts) < 2:
            continue
        left = re.sub(r"^\s*name\s*[:\-]\s*", "", parts[0], flags=re.IGNORECASE).strip()
        right = re.sub(r"^\s*(?:page\s*link|link|url)\s*[:\-]\s*", "", parts[1], flags=re.IGNORECASE).strip()
        fb_season = None
        if len(parts) >= 3 and parts[2]:
            s_raw = re.sub(r"^\s*(?:(?:fallback|default)\s*)?season\s*[:\-]?\s*", "", parts[2], flags=re.IGNORECASE).strip()
            s_val, s_ok = parse_season_number(s_raw)
            if s_ok:
                fb_season = s_val
        if left and right:
            entries.append((left, right, fb_season))
    return entries


async def _notify_admins(client, admin_ids, text: str) -> None:
    """Send HTML error/mismatch alert to owner and all admins without failing if one blocks the bot."""
    raw_ids = admin_ids() if callable(admin_ids) else (admin_ids or [])
    seen = set()
    for uid in raw_ids:
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            continue
        if uid_int <= 0 or uid_int in seen:
            continue
        seen.add(uid_int)
        try:
            await client.send_message(uid_int, text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        except Exception as exc:
            logger.debug("automation: failed notifying admin %s: %s", uid_int, exc)


async def _ensure_automation_indexes(db) -> None:
    try:
        await db.automation_channels.create_index("channel_id", unique=True)
        await db.automation_rules.create_index([("slug", 1), ("norm_name", 1)], unique=True)
    except Exception as exc:
        logger.debug("automation index creation skipped: %s", exc)


def _main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add Channel", callback_data="auto:add_ch"),
            InlineKeyboardButton("📝 Manual", callback_data="auto:manual"),
        ],
        [
            InlineKeyboardButton("📢 Channels", callback_data="auto:list_ch:1"),
            InlineKeyboardButton("🎬 Rules", callback_data="auto:list_rules:1"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="auto:menu"),
            InlineKeyboardButton("✖ Close", callback_data="auto:close"),
        ],
    ])


async def _render_menu_text(db) -> str:
    ch_on = await db.automation_channels.count_documents({"enabled": True})
    ch_all = await db.automation_channels.count_documents({})
    rule_on = await db.automation_rules.count_documents({"enabled": True})
    rule_all = await db.automation_rules.count_documents({})
    return (
        "<b>🤖 Automation Control Panel</b>\n\n"
        f"• <b>Monitored Channels:</b> <code>{ch_on}</code> active / <code>{ch_all}</code> total\n"
        f"• <b>Manual Rules (Unlimited):</b> <code>{rule_on}</code> active / <code>{rule_all}</code> total\n\n"
        "Use <b>Add Channel</b> to monitor unlimited channels.\n"
        "Use <b>Manual</b> to add 1 or bulk-paste unlimited pages (caption-only detection).\n"
        "Auto-posts to /autoubdate channels automatically once <b>480p, 720p &amp; 1080p</b> are added."
    )


async def _render_channels_view(message, db, page_num: int = 1) -> None:
    rows = await db.automation_channels.find({}).sort("created_at", -1).to_list(length=None)
    total = len(rows)
    if not rows:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Channel", callback_data="auto:add_ch")],
            [InlineKeyboardButton("⬅ Back", callback_data="auto:menu")],
        ])
        return await _safe_edit(message, "No monitored channels added yet.", reply_markup=kb)
    per_page = 8
    total_pages = max(1, (total + per_page - 1) // per_page)
    page_num = max(1, min(page_num, total_pages))
    slice_rows = rows[(page_num - 1) * per_page : page_num * per_page]
    lines = [f"<b>📢 Monitored Channels ({total} total — ALL active)</b>  Page {page_num}/{total_pages}\n"]
    btns = []
    for r in slice_rows:
        cid = int(r["channel_id"])
        raw_title = str(r.get("title") or cid)
        title = html.escape(raw_title)
        en = bool(r.get("enabled", True))
        lines.append(f"• {'✅' if en else '⏸'} {title} (<code>{cid}</code>)")
        btns.append([
            InlineKeyboardButton(f"{'⏸' if en else '▶'} {_safe_short_label(raw_title, 14)}", callback_data=f"auto:tog_ch:{cid}:{page_num}"),
            InlineKeyboardButton("✏️ Replace", callback_data=f"auto:rep_ch:{cid}"),
            InlineKeyboardButton("🗑 Del", callback_data=f"auto:del_ch:{cid}:{page_num}"),
        ])
    nav = []
    if page_num > 1:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"auto:list_ch:{page_num - 1}"))
    if page_num < total_pages:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"auto:list_ch:{page_num + 1}"))
    if nav:
        btns.append(nav)
    btns.append([
        InlineKeyboardButton("✅ All ON", callback_data="auto:ch_all:1"),
        InlineKeyboardButton("⏸ All OFF", callback_data="auto:ch_all:0"),
        InlineKeyboardButton("➕ Add", callback_data="auto:add_ch"),
    ])
    btns.append([InlineKeyboardButton("⬅ Back", callback_data="auto:menu")])
    await _safe_edit(message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(btns), parse_mode=ParseMode.HTML)


async def _render_rules_view(message, db, page_num: int = 1) -> None:
    rows = await db.automation_rules.find({}).sort("created_at", -1).to_list(length=None)
    total = len(rows)
    if not rows:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Manual Rule(s)", callback_data="auto:manual")],
            [InlineKeyboardButton("⬅ Back", callback_data="auto:menu")],
        ])
        return await _safe_edit(message, "No manual anime rules added yet.", reply_markup=kb)
    per_page = 8
    total_pages = max(1, (total + per_page - 1) // per_page)
    page_num = max(1, min(page_num, total_pages))
    slice_rows = rows[(page_num - 1) * per_page : page_num * per_page]
    lines = [f"<b>🎬 Manual Anime Rules ({total} total — ALL monitored)</b>  Page {page_num}/{total_pages}\n"]
    btns = []
    for r in slice_rows:
        rid = str(r.get("_id"))
        slug = str(r.get("slug") or "")
        raw_nm = str(r.get("name") or slug)
        nm = html.escape(raw_nm)
        en = bool(r.get("enabled", True))
        cnt = int(r.get("added_count") or 0)
        last = html.escape(str(r.get("last_match") or "—"))
        fb_s = r.get("fallback_season")
        fb_tag = f", Fallback: <b>S{int(fb_s):02d}</b>" if isinstance(fb_s, int) and 1 <= fb_s <= 99 else ""
        fb_btn_lbl = f"📅 S{int(fb_s):02d}" if isinstance(fb_s, int) and 1 <= fb_s <= 99 else "📅 S--"
        lines.append(f"• {'✅' if en else '⏸'} <b>{nm}</b> → <code>/title/{html.escape(slug)}</code> (Added: {cnt}, Last: {last}{fb_tag})")
        btns.append([
            InlineKeyboardButton(f"{'⏸' if en else '▶'} {_safe_short_label(raw_nm, 11)}", callback_data=f"auto:tog_rule:{rid}:{page_num}"),
            InlineKeyboardButton(fb_btn_lbl, callback_data=f"auto:fb_rule:{rid}:{page_num}"),
            InlineKeyboardButton("✏️", callback_data=f"auto:rep_rule:{rid}"),
            InlineKeyboardButton("🗑", callback_data=f"auto:del_rule:{rid}:{page_num}"),
        ])
    nav = []
    if page_num > 1:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"auto:list_rules:{page_num - 1}"))
    if page_num < total_pages:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"auto:list_rules:{page_num + 1}"))
    if nav:
        btns.append(nav)
    btns.append([
        InlineKeyboardButton("➕ Add / Bulk", callback_data="auto:manual"),
        InlineKeyboardButton("🔍 Search", callback_data="auto:search_rule"),
    ])
    btns.append([
        InlineKeyboardButton("✅ All ON", callback_data="auto:rules_all:1"),
        InlineKeyboardButton("⏸ All OFF", callback_data="auto:rules_all:0"),
        InlineKeyboardButton("🗑 Clear All", callback_data="auto:del_all_rules"),
    ])
    btns.append([InlineKeyboardButton("⬅ Back", callback_data="auto:menu")])
    await _safe_edit(message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(btns), parse_mode=ParseMode.HTML)


async def _verify_channel_access(client, raw_channel: str) -> tuple[bool, dict[str, Any], str]:
    """Verify the bot can access the channel and has required permissions."""
    target: Any = raw_channel.strip()
    if re.fullmatch(r"-?\d+", target):
        target = int(target)
    try:
        chat = await client.get_chat(target)
    except Exception as exc:
        return False, {}, f"Cannot access channel: {html.escape(str(exc))}"

    chat_id = int(chat.id)
    title = str(getattr(chat, "title", None) or getattr(chat, "username", None) or chat_id)
    username = str(getattr(chat, "username", None) or "")
    chat_type = str(getattr(chat, "type", "") or "").lower()

    try:
        member = await client.get_chat_member(chat_id, "me")
        status = getattr(member, "status", None)
        if status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER, ChatMemberStatus.MEMBER):
            return False, {}, f"Bot is not an active member/admin in <b>{html.escape(title)}</b>."
        is_admin = status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        if "channel" in chat_type and not is_admin:
            return False, {}, (
                f"Bot must be an <b>Administrator</b> in broadcast channel <b>{html.escape(title)}</b> "
                "to receive incoming posts automatically."
            )
    except Exception as exc:
        return False, {}, f"Permission check failed in <b>{html.escape(title)}</b>: {html.escape(str(exc))}"

    return True, {
        "channel_id": chat_id,
        "title": title,
        "username": username,
        "enabled": True,
    }, ""


async def _process_channel_media(
    *,
    client,
    message,
    db,
    files_col,
    generate_short_code,
    file_metadata_cls,
    get_public_base_url,
    admin_ids=None,
) -> None:
    """Background worker: parse caption ONLY, match manual rule, create watch link & update page."""
    try:
        chat_id = int(message.chat.id)
        ch_doc = await db.automation_channels.find_one({"channel_id": chat_id, "enabled": True})
        if not ch_doc:
            return

        caption = (message.caption or "").strip()
        if not caption:
            return

        ch_title = html.escape(str(ch_doc.get("title") or chat_id))
        cap_preview = html.escape(caption[:280])

        parsed = parse_caption_media_info(caption)
        if not parsed:
            await _notify_admins(
                client,
                admin_ids,
                f"⚠️ <b>Automation Detection Error</b>\n"
                f"• <b>Channel:</b> {ch_title} (<code>{chat_id}</code>)\n"
                f"• <b>Reason:</b> Could not detect Title / Season / Episode / Quality from caption.\n"
                f"• <b>Caption:</b> <code>{cap_preview}</code>",
            )
            return

        rules = await db.automation_rules.find({"enabled": True}).to_list(length=None)
        rule = match_rule_for_parsed(parsed, rules)
        if not rule:
            await _notify_admins(
                client,
                admin_ids,
                f"⚠️ <b>Automation Name Mismatch</b>\n"
                f"• <b>Channel:</b> {ch_title} (<code>{chat_id}</code>)\n"
                f"• <b>Detected Title:</b> <code>{html.escape(parsed['title'])}</code>\n"
                f"• <b>Episode / Quality:</b> <code>{parsed['group_key']} {parsed['quality']}</code>\n"
                f"• <b>Reason:</b> No matching Manual rule found in /automation.\n"
                f"• <b>Caption:</b> <code>{cap_preview}</code>",
            )
            return

        slug = str(rule.get("slug") or "").strip()
        if not slug:
            return

        media = message.video or message.document
        if not media:
            return

        season = parsed["season"]
        episode = parsed["episode"]
        quality = parsed["quality"]
        fb_season = rule.get("fallback_season")
        if (not parsed.get("season_explicit")) and isinstance(fb_season, int) and 1 <= fb_season <= 99:
            season = fb_season
            logger.info(
                "automation: caption had no explicit season (found E%s); using fallback season S%02d for %s",
                episode,
                season,
                slug,
            )
        group_key = f"S{season:02d}E{episode:02d}"

        lock = _get_page_lock(slug)
        async with lock:
            page = await db.catalog_pages.find_one({"slug": slug})
            if not page:
                logger.warning("automation: catalog page not found for slug=%s", slug)
                await _notify_admins(
                    client,
                    admin_ids,
                    f"❌ <b>Automation Page Missing</b>\n"
                    f"• <b>Rule:</b> {html.escape(str(rule.get('name') or slug))}\n"
                    f"• <b>Missing Slug:</b> <code>/title/{html.escape(slug)}</code>\n"
                    f"• <b>Episode / Quality:</b> <code>{group_key} {quality}</code>",
                )
                return

            groups = list(page.get("groups") or [])
            target_group = None
            for g in groups:
                if not isinstance(g, dict):
                    continue
                g_box = str(g.get("box") or "watch").strip().lower()
                if g_box == "download":
                    continue
                g_se = _parse_group_se(g.get("name") or "")
                if g_se == (season, episode) or str(g.get("name") or "").strip().upper() == group_key.upper():
                    target_group = g
                    break

            # Strict duplicate prevention for same episode + quality
            q_dup_re = re.compile(rf"(?<![0-9]){re.escape(quality.lower())}(?![0-9a-z])", re.IGNORECASE)
            if target_group is not None:
                for b in (target_group.get("buttons") or []):
                    if not isinstance(b, dict):
                        continue
                    b_name = str(b.get("name") or b.get("text") or "").strip().lower()
                    if q_dup_re.search(b_name):
                        logger.info("automation: duplicate skipped %s %s %s", slug, group_key, quality)
                        return

            # Reuse existing short_code if same Telegram file already indexed, else create new
            f_uniq = getattr(media, "file_unique_id", None) or ""
            or_clauses = [{"chat_id": chat_id, "message_id": message.id}]
            if f_uniq:
                or_clauses.append({"file_unique_id": f_uniq})
            existing_file = await files_col.find_one({"$or": or_clauses})
            if existing_file and existing_file.get("short_code"):
                short_code = str(existing_file["short_code"])
            else:
                short_code = generate_short_code()
                fname = str(getattr(media, "file_name", None) or f"{parsed['title']} {group_key} {quality}.mkv")
                fsize = int(getattr(media, "file_size", 0) or 0)
                fmime = str(getattr(media, "mime_type", None) or "video/x-matroska")
                doc = file_metadata_cls(
                    file_id=media.file_id,
                    file_unique_id=f_uniq,
                    filename=fname,
                    mime_type=fmime,
                    file_size=fsize,
                    uploader_id=0,
                    short_code=short_code,
                    chat_id=chat_id,
                    message_id=message.id,
                    expiry_time=None,
                ).dict()
                doc["content_type"] = "video" if message.video else "document"
                doc["automation_slug"] = slug
                await files_col.insert_one(doc)

            base_url = str(await get_public_base_url() or "").rstrip("/")
            watch_url = f"{base_url}/watch/{short_code}" if base_url else f"/watch/{short_code}"
            _fsize_for_btn = int(getattr(media, "file_size", 0) or 0)
            new_btn = {"name": quality, "url": watch_url, "file_size": _fsize_for_btn}
            if parsed.get("quality_inferred") or quality == "AUTO":
                new_btn["auto_size"] = True

            if target_group is None:
                target_group = {
                    "name": group_key,
                    "box": "watch",
                    "buttons": _assign_qualities_by_size([new_btn]),
                }
                groups.append(target_group)
            else:
                btns = list(target_group.get("buttons") or [])
                btns.append(new_btn)
                btns = _assign_qualities_by_size(btns)
                btns.sort(key=_quality_sort_key)
                target_group["buttons"] = btns
                if not target_group.get("box"):
                    target_group["box"] = "watch"

            groups.sort(key=_group_sort_key)
            now_dt = datetime.now(timezone.utc)
            await db.catalog_pages.update_one(
                {"slug": slug},
                {"$set": {"groups": groups, "updated_at": now_dt}},
            )
            await db.automation_rules.update_one(
                {"_id": rule["_id"]},
                {"$inc": {"added_count": 1}, "$set": {"last_match": f"{group_key} {quality}", "last_event_at": now_dt}},
            )
            logger.info("automation: added %s -> %s %s (%s)", slug, group_key, quality, watch_url)

            # Once 480p, 720p, and 1080p are all present for this episode group,
            # automatically broadcast to configured /autoubdate channels (once per episode).
            if has_all_autoupdate_qualities(target_group.get("buttons") or []):
                claim = await db.automation_rules.update_one(
                    {"_id": rule["_id"], "announced_groups": {"$ne": group_key}},
                    {"$addToSet": {"announced_groups": group_key}},
                )
                if getattr(claim, "modified_count", 0) > 0:
                    try:
                        from app.utils.autoupdate import broadcast_autoupdate
                        updated_page = await db.catalog_pages.find_one({"slug": slug})
                        sent = await broadcast_autoupdate(updated_page, client=client, new_groups=[target_group])
                        if sent and sent > 0:
                            logger.info("automation: auto-updated %s %s to %d channel(s)", slug, group_key, sent)
                            await _notify_admins(
                                client,
                                admin_ids,
                                f"📢 <b>Auto-Update Sent</b>\n"
                                f"• <b>Title:</b> {html.escape(str(rule.get('name') or slug))}\n"
                                f"• <b>Episode:</b> <code>{group_key}</code> (480p / 720p / 1080p)\n"
                                f"• <b>Channels Posted:</b> <code>{sent}</code>",
                            )
                        else:
                            # Release claim if nothing was sent (e.g. /autoubdate disabled or no channels yet)
                            await db.automation_rules.update_one(
                                {"_id": rule["_id"]},
                                {"$pull": {"announced_groups": group_key}},
                            )
                    except Exception as _au_exc:
                        logger.warning("automation: auto-update broadcast failed for %s %s: %s", slug, group_key, _au_exc)
                        await db.automation_rules.update_one(
                            {"_id": rule["_id"]},
                            {"$pull": {"announced_groups": group_key}},
                        )
    except Exception as exc:
        logger.exception("automation: error processing channel message: %s", exc)


def register_automation_handlers(
    bot,
    *,
    db,
    files_col,
    is_admin_user,
    generate_short_code,
    file_metadata_cls,
    get_public_base_url,
    admin_ids=None,
) -> None:
    """Attach /automation command, callbacks, prompt listener, and channel monitor to Pyrogram bot."""

    @bot.on_message(filters.command("automation") & filters.private)
    async def cmd_automation(client, message):
        user = message.from_user
        if not user or not is_admin_user(user.id):
            return await message.reply("⛔ Admin only command.")
        await _ensure_automation_indexes(db)
        _AWAITING_INPUT.pop(user.id, None)
        text = await _render_menu_text(db)
        await message.reply(text, reply_markup=_main_menu_kb(), parse_mode=ParseMode.HTML)

    @bot.on_callback_query(filters.regex(r"^auto:"))
    async def cb_automation(client, cq):
        user = cq.from_user
        if not user or not is_admin_user(user.id):
            return await cq.answer("Admin only", show_alert=True)
        await _ensure_automation_indexes(db)
        data = cq.data or ""

        if data == "auto:close":
            _AWAITING_INPUT.pop(user.id, None)
            try:
                await cq.message.delete()
            except Exception:
                pass
            return await cq.answer()

        if data == "auto:menu":
            _AWAITING_INPUT.pop(user.id, None)
            text = await _render_menu_text(db)
            await _safe_edit(cq.message, text, reply_markup=_main_menu_kb(), parse_mode=ParseMode.HTML)
            return await cq.answer()

        if data == "auto:add_ch":
            _AWAITING_INPUT[user.id] = {"step": "add_channel"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:menu")]])
            await _safe_edit(
                cq.message,
                "<b>➕ Add Monitored Channel</b>\n\n"
                "Send the <b>Channel ID</b> (e.g. <code>-1001234567890</code>), <code>@username</code>, or forward a message from the channel.\n\n"
                "Make sure the bot is added as <b>Administrator</b> in the channel.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:manual":
            _AWAITING_INPUT[user.id] = {"step": "manual_input"}
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🎬 Manage Rules", callback_data="auto:list_rules:1")],
                [InlineKeyboardButton("⬅ Back", callback_data="auto:menu")],
            ])
            await _safe_edit(
                cq.message,
                "<b>📝 Add Manual Anime Rule(s) — Unlimited</b>\n\n"
                "Send <b>1 or as many</b> entries as you want in one message:\n\n"
                "<b>Format 1 (Standard — optional Fallback Season):</b>\n"
                "<code>Name: One Piece\nPage Link: https://your-site.com/title/one-piece\nSeason: 2</code>\n\n"
                "<b>Format 2 (Bulk Pipe — optional 3rd column for Fallback Season):</b>\n"
                "<code>One Piece | https://your-site.com/title/one-piece | 2\nSolo Leveling | /title/solo-leveling</code>\n\n"
                "<i>If a caption only has episode (e.g. <code>E393</code> without season), the page's Fallback Season is used automatically.</i>\n\n"
                "Detection uses <b>captions only</b>. All rules are monitored automatically.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:list_ch" or data.startswith("auto:list_ch:"):
            pnum = int(data.split(":", 2)[2]) if data.startswith("auto:list_ch:") and data.split(":", 2)[2].isdigit() else 1
            await _render_channels_view(cq.message, db, pnum)
            return await cq.answer()

        if data.startswith("auto:ch_all:"):
            val = data.split(":", 2)[2] == "1"
            await db.automation_channels.update_many({}, {"$set": {"enabled": val}})
            await _render_channels_view(cq.message, db, 1)
            return await cq.answer(f"All channels {'enabled' if val else 'paused'}")

        if data.startswith("auto:rep_ch:"):
            cid = int(data.split(":", 2)[2])
            _AWAITING_INPUT[user.id] = {"step": "replace_channel", "old_channel_id": cid}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:list_ch:1")]])
            await _safe_edit(
                cq.message,
                f"<b>✏️ Replace Monitored Channel</b>\n"
                f"Replacing: <code>{cid}</code>\n\n"
                "Send the new <b>Channel ID</b>, <code>@username</code>, or forward a message from the new channel.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data.startswith("auto:tog_ch:"):
            parts = data.split(":")
            cid = int(parts[2])
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            doc = await db.automation_channels.find_one({"channel_id": cid})
            if doc:
                await db.automation_channels.update_one({"channel_id": cid}, {"$set": {"enabled": not bool(doc.get("enabled", True))}})
            await _render_channels_view(cq.message, db, pnum)
            return await cq.answer("Updated!")

        if data.startswith("auto:del_ch:"):
            parts = data.split(":")
            cid = int(parts[2])
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            await db.automation_channels.delete_one({"channel_id": cid})
            await _render_channels_view(cq.message, db, pnum)
            return await cq.answer("Channel removed")

        if data == "auto:search_rule":
            _AWAITING_INPUT[user.id] = {"step": "search_rule"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:list_rules:1")]])
            await _safe_edit(
                cq.message,
                "<b>🔍 Search Manual Rules</b>\n\n"
                "Send part of the <b>Anime Name</b> or <b>Page Slug</b> to find rules instantly for Replace / Toggle / Delete.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data in ("auto:rules_all:1", "auto:rules_all:0"):
            val = data.endswith(":1")
            await db.automation_rules.update_many({}, {"$set": {"enabled": val}})
            await _render_rules_view(cq.message, db, 1)
            return await cq.answer(f"All rules {'enabled' if val else 'paused'}")

        if data == "auto:del_all_rules":
            cnt = await db.automation_rules.count_documents({})
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(f"✅ Yes, Delete All ({cnt})", callback_data="auto:del_all_rules_confirm"),
                    InlineKeyboardButton("✖ Cancel", callback_data="auto:list_rules:1"),
                ]
            ])
            await _safe_edit(
                cq.message,
                f"<b>⚠️ Delete ALL Manual Rules?</b>\n\n"
                f"This will remove all <code>{cnt}</code> saved rules from automation (your catalog pages will NOT be deleted).",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:del_all_rules_confirm":
            res = await db.automation_rules.delete_many({})
            await _render_rules_view(cq.message, db, 1)
            return await cq.answer(f"Deleted {res.deleted_count} rules", show_alert=True)

        if data == "auto:list_rules" or data.startswith("auto:list_rules:"):
            pnum = int(data.split(":", 2)[2]) if data.startswith("auto:list_rules:") and data.split(":", 2)[2].isdigit() else 1
            await _render_rules_view(cq.message, db, pnum)
            return await cq.answer()

        if data.startswith("auto:tog_rule:"):
            from bson import ObjectId
            parts = data.split(":")
            rid = parts[2]
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            try:
                doc = await db.automation_rules.find_one({"_id": ObjectId(rid)})
                if doc:
                    await db.automation_rules.update_one({"_id": doc["_id"]}, {"$set": {"enabled": not bool(doc.get("enabled", True))}})
            except Exception:
                pass
            await _render_rules_view(cq.message, db, pnum)
            return await cq.answer("Rule toggled")

        if data.startswith("auto:fb_rule:"):
            from bson import ObjectId
            parts = data.split(":")
            rid = parts[2]
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            try:
                doc = await db.automation_rules.find_one({"_id": ObjectId(rid)})
            except Exception:
                doc = None
            if not doc:
                return await cq.answer("Rule not found", show_alert=True)
            cur_fb = doc.get("fallback_season")
            cur_fb_txt = f"<b>S{int(cur_fb):02d}</b>" if isinstance(cur_fb, int) and 1 <= cur_fb <= 99 else "<i>None (defaults to S01)</i>"
            _AWAITING_INPUT[user.id] = {
                "step": "set_fallback_season",
                "rule_id": rid,
                "page_num": pnum,
                "rule_name": str(doc.get("name") or doc.get("slug") or ""),
            }
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("S01", callback_data=f"auto:set_fb:{rid}:1:{pnum}"),
                    InlineKeyboardButton("S02", callback_data=f"auto:set_fb:{rid}:2:{pnum}"),
                    InlineKeyboardButton("S03", callback_data=f"auto:set_fb:{rid}:3:{pnum}"),
                    InlineKeyboardButton("S04", callback_data=f"auto:set_fb:{rid}:4:{pnum}"),
                    InlineKeyboardButton("S05", callback_data=f"auto:set_fb:{rid}:5:{pnum}"),
                ],
                [
                    InlineKeyboardButton("✖ Clear Fallback", callback_data=f"auto:set_fb:{rid}:0:{pnum}"),
                    InlineKeyboardButton("⬅ Back", callback_data=f"auto:list_rules:{pnum}"),
                ],
            ])
            await _safe_edit(
                cq.message,
                f"<b>📅 Fallback Season for Page</b>\n"
                f"• <b>Rule:</b> {html.escape(str(doc.get('name') or ''))}\n"
                f"• <b>Page:</b> <code>/title/{html.escape(str(doc.get('slug') or ''))}</code>\n"
                f"• <b>Current Fallback Season:</b> {cur_fb_txt}\n\n"
                "When a file caption has only an episode (e.g. <code>E393</code>) and NO season, this fallback season will be used automatically.\n\n"
                "Tap a quick season button below or send any season number (<code>1</code>–<code>99</code>, e.g. <code>2</code> or <code>S06</code>).\n"
                "Send <code>0</code> / <code>clear</code> to remove, or /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data.startswith("auto:set_fb:"):
            from bson import ObjectId
            parts = data.split(":")
            rid = parts[2]
            s_num = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            pnum = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 1
            _AWAITING_INPUT.pop(user.id, None)
            try:
                oid = ObjectId(rid)
                if 1 <= s_num <= 99:
                    await db.automation_rules.update_one(
                        {"_id": oid},
                        {"$set": {"fallback_season": s_num, "updated_at": datetime.now(timezone.utc)}},
                    )
                    toast = f"Fallback season set to S{s_num:02d}"
                else:
                    await db.automation_rules.update_one(
                        {"_id": oid},
                        {"$unset": {"fallback_season": ""}, "$set": {"updated_at": datetime.now(timezone.utc)}},
                    )
                    toast = "Fallback season cleared"
            except Exception:
                toast = "Rule not found"
            await _render_rules_view(cq.message, db, pnum)
            return await cq.answer(toast)

        if data.startswith("auto:rep_rule:"):
            from bson import ObjectId
            rid = data.split(":", 2)[2]
            try:
                doc = await db.automation_rules.find_one({"_id": ObjectId(rid)})
            except Exception:
                doc = None
            if not doc:
                return await cq.answer("Rule not found", show_alert=True)
            cur_fb = doc.get("fallback_season")
            fb_line = f" | Fallback: <b>S{int(cur_fb):02d}</b>" if isinstance(cur_fb, int) and 1 <= cur_fb <= 99 else ""
            _AWAITING_INPUT[user.id] = {
                "step": "manual_replace",
                "rule_id": rid,
                "old_name": str(doc.get("name") or ""),
                "old_link": str(doc.get("page_link") or f"/title/{doc.get('slug') or ''}"),
                "old_slug": str(doc.get("slug") or ""),
                "old_fallback_season": cur_fb if isinstance(cur_fb, int) and 1 <= cur_fb <= 99 else None,
            }
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:list_rules:1")]])
            await _safe_edit(
                cq.message,
                f"<b>✏️ Replace Manual Rule</b>\n"
                f"Current: <b>{html.escape(str(doc.get('name') or ''))}</b> → <code>/title/{html.escape(str(doc.get('slug') or ''))}</code>{fb_line}\n\n"
                "Send new <b>Name</b>, <b>Page Link</b>, <b>Season</b> (fallback), or any combination:\n"
                "<code>Name: New Anime Name\nPage Link: https://your-site.com/title/new-anime-slug\nSeason: 2</code>\n"
                "<i>Tip: Sending only one field keeps the others unchanged. Use Season: 0 to clear fallback season.</i>\n\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data.startswith("auto:del_rule:"):
            from bson import ObjectId
            parts = data.split(":")
            rid = parts[2]
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            deleted = False
            try:
                res = await db.automation_rules.delete_one({"_id": ObjectId(rid)})
                deleted = res.deleted_count > 0
            except Exception:
                res = await db.automation_rules.delete_one({"slug": rid})
                deleted = res.deleted_count > 0
            await _render_rules_view(cq.message, db, pnum)
            return await cq.answer("Rule deleted" if deleted else "Rule not found")

    @bot.on_message(filters.private & ~filters.command(["automation"]), group=24)
    async def handle_automation_input(client, message):
        user = message.from_user
        if not user or not is_admin_user(user.id):
            return
        state = _AWAITING_INPUT.get(user.id)
        if not state:
            return
        raw = (message.text or message.caption or "").strip()
        if raw.lower() == "/cancel":
            _AWAITING_INPUT.pop(user.id, None)
            return await message.reply("✖ Automation prompt cancelled.")
        # Do not hijack unrelated slash commands (e.g. /start, /help, /traffic)
        if raw.startswith("/") and not raw.startswith("/title/"):
            return

        step = state.get("step")
        if step == "search_rule":
            q = raw.strip()
            if not q:
                return await message.reply("❌ Send a name or slug keyword (or /cancel).")
            q_norm = normalize_title(q)
            q_esc = re.escape(q)
            rows = await db.automation_rules.find({
                "$or": [
                    {"name": {"$regex": q_esc, "$options": "i"}},
                    {"slug": {"$regex": q_esc, "$options": "i"}},
                    *([{"norm_name": {"$regex": re.escape(q_norm), "$options": "i"}}] if q_norm else []),
                ]
            }).sort("created_at", -1).to_list(length=30)
            _AWAITING_INPUT.pop(user.id, None)
            if not rows:
                return await message.reply(
                    f"No rules matched <code>{html.escape(q)}</code>.",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎬 All Rules", callback_data="auto:list_rules:1")]]),
                    parse_mode=ParseMode.HTML,
                )
            lines = [f"<b>🔍 Search Results for</b> <code>{html.escape(q)}</code> ({len(rows)} found)\n"]
            btns = []
            for r in rows[:10]:
                rid = str(r.get("_id"))
                slug = str(r.get("slug") or "")
                raw_nm = str(r.get("name") or slug)
                en = bool(r.get("enabled", True))
                fb_s = r.get("fallback_season")
                fb_tag = f" [Fallback: <b>S{int(fb_s):02d}</b>]" if isinstance(fb_s, int) and 1 <= fb_s <= 99 else ""
                fb_btn_lbl = f"📅 S{int(fb_s):02d}" if isinstance(fb_s, int) and 1 <= fb_s <= 99 else "📅 S--"
                lines.append(f"• {'✅' if en else '⏸'} <b>{html.escape(raw_nm)}</b> → <code>/title/{html.escape(slug)}</code>{fb_tag}")
                btns.append([
                    InlineKeyboardButton(f"{'⏸' if en else '▶'} {_safe_short_label(raw_nm, 11)}", callback_data=f"auto:tog_rule:{rid}:1"),
                    InlineKeyboardButton(fb_btn_lbl, callback_data=f"auto:fb_rule:{rid}:1"),
                    InlineKeyboardButton("✏️", callback_data=f"auto:rep_rule:{rid}"),
                    InlineKeyboardButton("🗑", callback_data=f"auto:del_rule:{rid}:1"),
                ])
            btns.append([InlineKeyboardButton("🎬 All Rules", callback_data="auto:list_rules:1")])
            return await message.reply("\n".join(lines), reply_markup=InlineKeyboardMarkup(btns), parse_mode=ParseMode.HTML)

        if step == "replace_channel":
            fwd_chat = getattr(message, "forward_from_chat", None)
            ch_ref = str(fwd_chat.id) if fwd_chat else raw
            if not ch_ref:
                return await message.reply("❌ Please send a valid new Channel ID or forward a post.")
            status = await message.reply("⏳ Verifying new channel access & permissions…")
            ok, info, err = await _verify_channel_access(client, ch_ref)
            if not ok:
                return await status.edit_text(f"❌ {err}\n\nSend another Channel ID (or /cancel):", parse_mode=ParseMode.HTML)
            old_cid = int(state.get("old_channel_id") or 0)
            _AWAITING_INPUT.pop(user.id, None)
            now_dt = datetime.now(timezone.utc)
            if old_cid and old_cid != info["channel_id"]:
                await db.automation_channels.delete_one({"channel_id": old_cid})
            await db.automation_channels.update_one(
                {"channel_id": info["channel_id"]},
                {
                    "$set": {
                        "channel_id": info["channel_id"],
                        "title": info["title"],
                        "username": info["username"],
                        "enabled": True,
                        "added_by": user.id,
                        "updated_at": now_dt,
                    },
                    "$setOnInsert": {"created_at": now_dt},
                },
                upsert=True,
            )
            return await status.edit_text(
                f"✅ <b>Channel Replaced</b>\n• <b>Old:</b> <code>{old_cid}</code>\n• <b>New:</b> {html.escape(info['title'])} (<code>{info['channel_id']}</code>)",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📢 Channels", callback_data="auto:list_ch:1")]]),
                parse_mode=ParseMode.HTML,
            )

        if step == "add_channel":
            fwd_chat = getattr(message, "forward_from_chat", None)
            ch_ref = str(fwd_chat.id) if fwd_chat else raw
            if not ch_ref:
                return await message.reply("❌ Please send a valid Channel ID (e.g. <code>-1001234567890</code>) or forward a post from the channel.", parse_mode=ParseMode.HTML)
            status = await message.reply("⏳ Verifying channel access & permissions…")
            ok, info, err = await _verify_channel_access(client, ch_ref)
            if not ok:
                return await status.edit_text(f"❌ {err}\n\nPlease fix permissions and send the Channel ID again (or /cancel):", parse_mode=ParseMode.HTML)
            _AWAITING_INPUT.pop(user.id, None)
            await db.automation_channels.update_one(
                {"channel_id": info["channel_id"]},
                {
                    "$set": {
                        "channel_id": info["channel_id"],
                        "title": info["title"],
                        "username": info["username"],
                        "enabled": True,
                        "added_by": user.id,
                        "updated_at": datetime.now(timezone.utc),
                    },
                    "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
                },
                upsert=True,
            )
            return await status.edit_text(
                f"✅ <b>Channel Added for Monitoring</b>\n"
                f"• <b>Title:</b> {html.escape(info['title'])}\n"
                f"• <b>ID:</b> <code>{info['channel_id']}</code>\n\n"
                "Incoming (and edited) videos/documents matching your Manual rules will be detected by <b>caption only</b>.",
                reply_markup=_main_menu_kb(),
                parse_mode=ParseMode.HTML,
            )

        if step == "set_fallback_season":
            from bson import ObjectId
            s_val, s_ok = parse_season_number(raw)
            if not s_ok:
                return await message.reply(
                    "❌ Invalid season. Send a number from <code>1</code> to <code>99</code> (e.g. <code>2</code> or <code>S02</code>), or <code>0</code> / <code>clear</code> to remove (or /cancel):",
                    parse_mode=ParseMode.HTML,
                )
            rid = state.get("rule_id")
            pnum = int(state.get("page_num") or 1)
            rname = str(state.get("rule_name") or "Rule")
            _AWAITING_INPUT.pop(user.id, None)
            now_dt = datetime.now(timezone.utc)
            if s_val is not None:
                await db.automation_rules.update_one(
                    {"_id": ObjectId(rid)},
                    {"$set": {"fallback_season": s_val, "updated_at": now_dt}},
                )
                msg_txt = (
                    f"✅ <b>Fallback Season Updated</b>\n"
                    f"• <b>Rule:</b> {html.escape(rname)}\n"
                    f"• <b>Fallback Season:</b> <code>S{s_val:02d}</code>\n\n"
                    "Captions with only episode (e.g. <code>E393</code>) will now automatically use this season."
                )
            else:
                await db.automation_rules.update_one(
                    {"_id": ObjectId(rid)},
                    {"$unset": {"fallback_season": ""}, "$set": {"updated_at": now_dt}},
                )
                msg_txt = (
                    f"✅ <b>Fallback Season Cleared</b>\n"
                    f"• <b>Rule:</b> {html.escape(rname)}\n"
                    "Captions without a season will default to <code>S01</code>."
                )
            return await message.reply(
                msg_txt,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎬 Manage Rules", callback_data=f"auto:list_rules:{pnum}")],
                    [InlineKeyboardButton("⬅ Menu", callback_data="auto:menu")],
                ]),
                parse_mode=ParseMode.HTML,
            )

        if step == "manual_replace":
            from bson import ObjectId
            name_m = re.search(r"^\s*name\s*[:\-]\s*(.+)$", raw, re.IGNORECASE | re.MULTILINE)
            link_m = re.search(r"^\s*(?:page\s*link|link|url)\s*[:\-]\s*(\S+)\s*$", raw, re.IGNORECASE | re.MULTILINE)
            season_m = re.search(r"^\s*(?:(?:fallback|default)\s*)?season\s*[:\-]\s*(.+?)\s*$", raw, re.IGNORECASE | re.MULTILINE)
            pipe_entries = parse_manual_rule_entries(raw) if not (name_m or link_m or season_m) else []
            fb_season = state.get("old_fallback_season")
            if pipe_entries:
                name, page_link, p_fb = pipe_entries[0]
                if p_fb is not None:
                    fb_season = p_fb
            else:
                name = name_m.group(1).strip() if name_m else str(state.get("old_name") or "")
                page_link = link_m.group(1).strip() if link_m else str(state.get("old_link") or "")
                if season_m:
                    s_val, s_ok = parse_season_number(season_m.group(1))
                    if not s_ok:
                        return await message.reply(
                            "❌ Invalid Season value. Use <code>1</code>–<code>99</code> (e.g. <code>Season: 2</code>) or <code>Season: 0</code> to clear.",
                            parse_mode=ParseMode.HTML,
                        )
                    fb_season = s_val

            if not name or not page_link:
                return await message.reply(
                    "❌ Provide <b>Name</b>, <b>Page Link</b>, or both:\n"
                    "<code>Name: New Anime Name\nPage Link: https://your-site.com/title/new-anime-slug</code>",
                    parse_mode=ParseMode.HTML,
                )

            slug = extract_slug_from_page_link(page_link)
            if not slug:
                return await message.reply(
                    "❌ Invalid Page Link. Expected format like <code>https://your-site.com/title/the-ramparts-of-ice</code>.",
                    parse_mode=ParseMode.HTML,
                )

            page = await db.catalog_pages.find_one({"slug": slug}, {"slug": 1, "title": 1, "name": 1})
            if not page:
                return await message.reply(
                    f"❌ No catalog page found for slug <code>{html.escape(slug)}</code>.\nPlease check the Page Link and try again (or /cancel):",
                    parse_mode=ParseMode.HTML,
                )

            norm_name = normalize_title(name)
            if not norm_name:
                return await message.reply("❌ Invalid anime name. Please try again.")

            replace_rid = state.get("rule_id")
            _AWAITING_INPUT.pop(user.id, None)
            now_dt = datetime.now(timezone.utc)
            oid = ObjectId(replace_rid)
            clash = await db.automation_rules.find_one({"slug": slug, "norm_name": norm_name, "_id": {"$ne": oid}})
            _fb_set = {"fallback_season": fb_season} if isinstance(fb_season, int) and 1 <= fb_season <= 99 else {}
            _fb_unset = {} if _fb_set else {"fallback_season": ""}
            if clash:
                await db.automation_rules.delete_one({"_id": oid})
                _op: dict[str, Any] = {"$set": {"name": name, "page_link": page_link, "enabled": True, "added_by": user.id, "updated_at": now_dt, **_fb_set}}
                if _fb_unset:
                    _op["$unset"] = _fb_unset
                await db.automation_rules.update_one({"_id": clash["_id"]}, _op)
            else:
                _op = {
                    "$set": {
                        "name": name,
                        "norm_name": norm_name,
                        "slug": slug,
                        "page_link": page_link,
                        "enabled": True,
                        "added_by": user.id,
                        "updated_at": now_dt,
                        **_fb_set,
                    }
                }
                if _fb_unset:
                    _op["$unset"] = _fb_unset
                await db.automation_rules.update_one({"_id": oid}, _op)
            fb_info = f"\n• <b>Fallback Season:</b> <code>S{fb_season:02d}</code>" if _fb_set else ""
            return await message.reply(
                f"✅ <b>Manual Rule Replaced</b>\n"
                f"• <b>Name:</b> {html.escape(name)}\n"
                f"• <b>Page Slug:</b> <code>/title/{html.escape(slug)}</code>{fb_info}\n"
                f"• <b>Mode:</b> Caption-only detection (watch links only)",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎬 Manage Rules", callback_data="auto:list_rules:1")],
                    [InlineKeyboardButton("⬅ Menu", callback_data="auto:menu")],
                ]),
                parse_mode=ParseMode.HTML,
            )

        if step == "manual_input":
            entries = parse_manual_rule_entries(raw)
            if not entries:
                return await message.reply(
                    "❌ Please provide 1 or more rules:\n"
                    "<code>Name: The Ramparts of Ice\nPage Link: https://your-site.com/title/the-ramparts-of-ice</code>\n"
                    "or bulk pipe format:\n"
                    "<code>The Ramparts of Ice | https://your-site.com/title/the-ramparts-of-ice</code>",
                    parse_mode=ParseMode.HTML,
                )

            saved = []
            errors = []
            now_dt = datetime.now(timezone.utc)
            for name, page_link, fb_season in entries:
                slug = extract_slug_from_page_link(page_link)
                if not slug:
                    errors.append(f"{html.escape(name)} — invalid link")
                    continue
                page = await db.catalog_pages.find_one({"slug": slug}, {"slug": 1})
                if not page:
                    errors.append(f"{html.escape(name)} — slug <code>{html.escape(slug)}</code> not found")
                    continue
                norm_name = normalize_title(name)
                if not norm_name:
                    errors.append(f"{html.escape(name)} — invalid name")
                    continue
                set_doc: dict[str, Any] = {
                    "name": name,
                    "norm_name": norm_name,
                    "slug": slug,
                    "page_link": page_link,
                    "enabled": True,
                    "added_by": user.id,
                    "updated_at": now_dt,
                }
                if isinstance(fb_season, int) and 1 <= fb_season <= 99:
                    set_doc["fallback_season"] = fb_season
                await db.automation_rules.update_one(
                    {"slug": slug, "norm_name": norm_name},
                    {
                        "$set": set_doc,
                        "$setOnInsert": {"created_at": now_dt, "added_count": 0},
                    },
                    upsert=True,
                )
                saved.append((name, slug, fb_season))

            if saved:
                _AWAITING_INPUT.pop(user.id, None)
            lines = []
            if saved:
                lines.append(f"✅ <b>Saved {len(saved)} Manual Rule(s)</b> (ALL monitored automatically):")
                for nm, sl, fb_s in saved[:15]:
                    fb_note = f" [Fallback: <b>S{fb_s:02d}</b>]" if isinstance(fb_s, int) and 1 <= fb_s <= 99 else ""
                    lines.append(f"• <b>{html.escape(nm)}</b> → <code>/title/{html.escape(sl)}</code>{fb_note}")
                if len(saved) > 15:
                    lines.append(f"• …and {len(saved) - 15} more")
            if errors:
                lines.append(f"\n⚠️ <b>Skipped {len(errors)}:</b>")
                for e in errors[:10]:
                    lines.append(f"• {e}")
                if len(errors) > 10:
                    lines.append(f"• …and {len(errors) - 10} more")
            if not saved:
                lines.append("\nFix the entries and send again (or /cancel).")
                return await message.reply("\n".join(lines), parse_mode=ParseMode.HTML)
            return await message.reply(
                "\n".join(lines),
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎬 Manage Rules", callback_data="auto:list_rules:1")],
                    [InlineKeyboardButton("➕ Add More", callback_data="auto:manual"), InlineKeyboardButton("⬅ Menu", callback_data="auto:menu")],
                ]),
                parse_mode=ParseMode.HTML,
            )

    @bot.on_message(filters.channel & (filters.document | filters.video), group=25)
    async def monitor_automation_channels(client, message):
        _spawn_bg(
            _process_channel_media(
                client=client,
                message=message,
                db=db,
                files_col=files_col,
                generate_short_code=generate_short_code,
                file_metadata_cls=file_metadata_cls,
                get_public_base_url=get_public_base_url,
                admin_ids=admin_ids,
            )
        )

    @bot.on_edited_message(filters.channel & (filters.document | filters.video), group=25)
    async def monitor_automation_edited_channels(client, message):
        _spawn_bg(
            _process_channel_media(
                client=client,
                message=message,
                db=db,
                files_col=files_col,
                generate_short_code=generate_short_code,
                file_metadata_cls=file_metadata_cls,
                get_public_base_url=get_public_base_url,
                admin_ids=admin_ids,
            )
        )
