"""Telegram /automation command: multi-channel caption-only anime detector & page auto-updater.

Features:
- Admin-only /automation control panel with:
  * Add Channel (verifies bot access & permissions before saving to MongoDB)
  * Manual Rule (Name + Page Link; validates slug in db.catalog_pages)
  * Channels & Rules management (view, toggle, remove)
- Strictly detects title, season, episode, and quality from CAPTION ONLY.
- Ignores technical metadata (x264, WEB-DL, NF, Multi Audio, ESub, size lines, emojis, etc.).
- Automatically creates/reuses watch short_code in db.files and inserts sorted
  quality-specific watch links ONLY into SxxExx groups inside db.catalog_pages.
- Prevents duplicate entries for the same episode + quality.
- Per-page asyncio.Lock ensures simultaneous 480p/720p/1080p posts never clobber each other.
- Runs monitoring & page updates in background tasks without blocking other bot operations.
- Persists all automation settings in MongoDB across bot restarts.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from pyrogram import filters
from pyrogram.enums import ChatMemberStatus, ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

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

# Technical tokens to strip when normalizing title from captions
_TECH_STRIP_RE = re.compile(
    r"\b("
    r"x264|x265|h\.?264|h\.?265|hevc|av1|vp9|xvid|divx|"
    r"web[\s\-]?dl|web[\s\-]?rip|webrip|blu[\s\-]?ray|bd[\s\-]?rip|br[\s\-]?rip|"
    r"hd[\s\-]?rip|dvd[\s\-]?rip|hdtv|remux|"
    r"nf|netflix|amzn|amazon|dsnp|disney\+?|cr|crunchyroll|hulu|max|atvp|jc|jio|hs|hotstar|"
    r"multi[\s\-]?audio|dual[\s\-]?audio|multi|dual|sub|dub|dubbed|subbed|"
    r"e[\s\-]?sub(?:s)?|m[\s\-]?sub(?:s)?|h[\s\-]?sub(?:s)?|soft[\s\-]?sub(?:s)?|hard[\s\-]?sub(?:s)?|"
    r"aac|ac3|eac3|e[\s\-]?ac3|ddp(?:\d\.\d)?|dd(?:\d\.\d)?|dts|atmos|opus|flac|mp3|"
    r"10[\s\-]?bit|8[\s\-]?bit|hdr10\+?|hdr|sdr|dv|dolby[\s\-]?vision|"
    r"proper|repack|internal|uncut|extended|remastered|v2|v3|"
    r"mkv|mp4|avi|webm|mov"
    r")\b",
    re.IGNORECASE,
)

_SIZE_LINE_RE = re.compile(
    r"(?:size\s*[:\-]|^\s*[\W_]*size\b|\b\d+(?:\.\d+)?\s*(?:kb|mb|gb|tb)\b)",
    re.IGNORECASE,
)

_SE_RE = re.compile(
    r"\bS(?P<season>\d{1,2})\s*[-_.\s]*E(?P<episode>\d{1,3})\b"
    r"|\b(?P<season2>\d{1,2})x(?P<episode2>\d{1,3})\b"
    r"|\bSeason\s*(?P<season3>\d{1,2})\s*[-_.\s]*Ep(?:isode)?\s*(?P<episode3>\d{1,3})\b",
    re.IGNORECASE,
)

_QUALITY_RE = re.compile(r"\b(2160p|1440p|1080p|720p|540p|480p|360p|240p|4k)\b", re.IGNORECASE)

_GROUP_SE_RE = re.compile(r"^S(\d{1,2})E(\d{1,3})$", re.IGNORECASE)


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


import unicodedata

_LEADING_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)


def normalize_title(text: str) -> str:
    """Normalize an anime title strictly across all symbols, marks, diacritics, and punctuation."""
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
        # Fallback: accept /movies/<slug> or /series/<slug> or /anime/<slug>
        m2 = re.match(r"^(?:movies?|series|anime|show|page)/([^/?#]+)$", path, re.IGNORECASE)
        if m2:
            return m2.group(1).strip()
    except Exception:
        pass
    return None


def parse_caption_media_info(caption: str) -> Optional[dict[str, Any]]:
    """Parse title, season, episode, and quality strictly from a Telegram CAPTION.

    Returns dict with keys: title, norm_title, season, episode, group_key, quality
    or None if required fields (title, season, episode, quality) are missing.
    """
    if not caption or not str(caption).strip():
        return None

    # Keep only non-size lines (prefer first line containing season/episode marker)
    lines = [ln.strip() for ln in str(caption).splitlines() if ln.strip()]
    candidate = ""
    for ln in lines:
        if _SIZE_LINE_RE.search(ln) and not _SE_RE.search(ln):
            continue
        if _SE_RE.search(ln):
            candidate = ln
            break
    if not candidate:
        return None

    se_match = _SE_RE.search(candidate)
    if not se_match:
        return None
    season_str = se_match.group("season") or se_match.group("season2") or se_match.group("season3")
    ep_str = se_match.group("episode") or se_match.group("episode2") or se_match.group("episode3")
    season = int(season_str)
    episode = int(ep_str)
    group_key = f"S{season:02d}E{episode:02d}"

    # Search quality across candidate line first, then full caption
    q_match = _QUALITY_RE.search(candidate) or _QUALITY_RE.search(caption)
    if not q_match:
        return None
    raw_q = q_match.group(1).lower()
    quality = "2160p" if raw_q == "4k" else raw_q

    # Title is everything before the season/episode marker
    raw_title = candidate[: se_match.start()]
    # Preserve title text inside decorative brackets (e.g. 【The Ramparts of Ice】) while stripping non-title tags
    raw_title = re.sub(r"^[\s🎬🎥📺🔥✨⭐•\-_|:]+", "", raw_title)
    raw_title = re.sub(r"[\[\]\(\)\{\}【】「」『』《》〈〉]+", " ", raw_title)
    raw_title = raw_title.replace(".", " ").replace("_", " ")
    raw_title = _TECH_STRIP_RE.sub(" ", raw_title)
    raw_title = re.sub(r"[^\w\s'&:\-]", " ", raw_title, flags=re.UNICODE)
    raw_title = re.sub(r"[\-:\s]+$", "", raw_title)
    raw_title = re.sub(r"\s+", " ", raw_title).strip()

    norm_title = normalize_title(raw_title)
    if not norm_title:
        return None

    return {
        "title": raw_title,
        "norm_title": norm_title,
        "season": season,
        "episode": episode,
        "group_key": group_key,
        "quality": quality,
    }


def _quality_sort_key(btn: dict[str, Any]) -> tuple[int, str]:
    nm = str(btn.get("name") or "").strip().lower()
    for q, rank in _QUALITY_ORDER.items():
        if q in nm:
            return (rank, nm)
    return (9999, nm)


def _group_sort_key(g: dict[str, Any]) -> tuple[int, int, int, str]:
    nm = str(g.get("name") or "").strip()
    m = _GROUP_SE_RE.match(nm)
    if m:
        return (0, int(m.group(1)), int(m.group(2)), nm)
    return (1, 999, 999, nm.lower())


def match_rule_for_parsed(parsed: dict[str, Any], rules: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Match caption title to manual rule strictly across symbols, marks, leading articles, and shortened prefixes.

    Examples when manual rule is 'The Ramparts of Ice':
    - 'The Ramparts of Ice'   -> MATCH (exact)
    - 'Ramparts of Ice'       -> MATCH (article-stripped)
    - 'The Ramparts'          -> MATCH (shortened prefix / core title)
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
        # 3. Rule core appears as exact word sequence inside caption ("Ramparts of Ice" inside "... Ramparts of Ice ...")
        elif r_core and len(r_core) >= 3 and re.search(rf"(?:^|\s){re.escape(r_core)}(?:\s|$)", cap_core):
            score = 800 + len(r_core)
        # 4. Shortened caption title matches start of rule ("The Ramparts" -> "The Ramparts of Ice")
        elif (
            cap_core
            and len(cap_core) >= 4
            and r_core
            and len(cap_tokens) >= 1
            and r_core.startswith(cap_core)
            and (len(r_core) == len(cap_core) or r_core[len(cap_core):len(cap_core)+1] == " ")
        ):
            score = 700 + len(cap_core)
        # 5. All non-trivial caption tokens appear in rule tokens (strict core match)
        elif (
            len(cap_tokens) >= 1
            and len(r_tokens) >= 1
            and all(tok in r_tokens for tok in cap_tokens)
            and len("".join(cap_tokens)) >= 4
        ):
            score = 600 + len(" ".join(cap_tokens))

        if score > best_score:
            best_score = score
            best_rule = rule

    return best_rule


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



def parse_manual_rule_entries(raw: str) -> list[tuple[str, str]]:
    """Parse 1 or UNLIMITED (Name, Page Link) pairs from admin message.

    Supported formats (can be mixed in one message):
      1. Multi-block:
         Name: The Ramparts of Ice
         Page Link: https://site.com/title/the-ramparts-of-ice

         Name: Solo Leveling
         Page Link: https://site.com/title/solo-leveling
      2. One-per-line pipe format:
         The Ramparts of Ice | https://site.com/title/the-ramparts-of-ice
         Solo Leveling | /title/solo-leveling
    """
    text = (raw or "").strip()
    if not text:
        return []

    entries: list[tuple[str, str]] = []
    # First parse labeled blocks (Name: ... + Page Link:/Link:/URL: ...)
    name_matches = list(re.finditer(r"^\s*name\s*[:\-]\s*(.+)$", text, re.IGNORECASE | re.MULTILINE))
    if name_matches:
        for idx, nm in enumerate(name_matches):
            start = nm.end()
            end = name_matches[idx + 1].start() if idx + 1 < len(name_matches) else len(text)
            chunk = text[start:end]
            lm = re.search(r"^\s*(?:page\s*link|link|url)\s*[:\-]\s*(\S+)$", chunk, re.IGNORECASE | re.MULTILINE)
            if lm:
                entries.append((nm.group(1).strip(), lm.group(1).strip()))
        if entries:
            return entries

    # Fallback: parse pipe-separated lines "Anime Name | https://..."
    for line in text.splitlines():
        ln = line.strip()
        if not ln or "|" not in ln:
            continue
        left, right = ln.split("|", 1)
        left = re.sub(r"^\s*name\s*[:\-]\s*", "", left.strip(), flags=re.IGNORECASE).strip()
        right = re.sub(r"^\s*(?:page\s*link|link|url)\s*[:\-]\s*", "", right.strip(), flags=re.IGNORECASE).strip()
        if left and right:
            entries.append((left, right))
    return entries


def _safe_short_label(text: str, limit: int = 16) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return (s[:limit - 1] + "…") if len(s) > limit else s


def _main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add Channel", callback_data="auto:add_ch"),
            InlineKeyboardButton("📝 Manual", callback_data="auto:manual"),
        ],
        [
            InlineKeyboardButton("📢 Channels", callback_data="auto:list_ch"),
            InlineKeyboardButton("🎬 Rules", callback_data="auto:list_rules"),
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
        "Use <b>Manual</b> to add 1 or bulk-paste unlimited pages (caption-only detection)."
    )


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

    try:
        member = await client.get_chat_member(chat_id, "me")
        status = getattr(member, "status", None)
        if status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER, ChatMemberStatus.MEMBER):
            return False, {}, f"Bot is not an active member/admin in <b>{html.escape(title)}</b>."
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
    admin_ids: list[int] | None = None,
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
                admin_ids or [],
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
                admin_ids or [],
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

        quality = parsed["quality"]
        group_key = parsed["group_key"]

        lock = _get_page_lock(slug)
        async with lock:
            page = await db.catalog_pages.find_one({"slug": slug})
            if not page:
                logger.warning("automation: catalog page not found for slug=%s", slug)
                await _notify_admins(
                    client,
                    admin_ids or [],
                    f"❌ <b>Automation Page Missing</b>\n"
                    f"• <b>Rule:</b> {html.escape(str(rule.get('name') or slug))}\n"
                    f"• <b>Missing Slug:</b> <code>/title/{html.escape(slug)}</code>\n"
                    f"• <b>Episode / Quality:</b> <code>{group_key} {quality}</code>",
                )
                return

            groups = list(page.get("groups") or [])
            target_group = None
            for g in groups:
                if isinstance(g, dict) and str(g.get("name") or "").strip().upper() == group_key.upper():
                    target_group = g
                    break

            # Strict duplicate prevention for same episode + quality
            if target_group is not None:
                existing_btns = target_group.get("buttons") or []
                for b in existing_btns:
                    if not isinstance(b, dict):
                        continue
                    b_name = str(b.get("name") or b.get("text") or "").strip().lower()
                    if b_name == quality.lower() or re.fullmatch(rf"{re.escape(quality.lower())}", b_name):
                        logger.info("automation: duplicate skipped %s %s %s", slug, group_key, quality)
                        return

            # Reuse existing short_code if same Telegram file already indexed, else create new
            existing_file = await files_col.find_one({
                "$or": [
                    {"chat_id": chat_id, "message_id": message.id},
                    {"file_unique_id": getattr(media, "file_unique_id", None) or "__none__"},
                ]
            })
            if existing_file and existing_file.get("short_code"):
                short_code = str(existing_file["short_code"])
            else:
                short_code = generate_short_code()
                fname = str(getattr(media, "file_name", None) or f"{parsed['title']} {group_key} {quality}.mkv")
                fsize = int(getattr(media, "file_size", 0) or 0)
                fmime = str(getattr(media, "mime_type", None) or "video/x-matroska")
                doc = file_metadata_cls(
                    file_id=media.file_id,
                    file_unique_id=getattr(media, "file_unique_id", "") or "",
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
            new_btn = {"name": quality, "url": watch_url}

            if target_group is None:
                target_group = {
                    "name": group_key,
                    "box": "watch",
                    "buttons": [new_btn],
                }
                groups.append(target_group)
            else:
                btns = list(target_group.get("buttons") or [])
                btns.append(new_btn)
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
    admin_ids: list[int] | None = None,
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
            await cq.message.edit_text(text, reply_markup=_main_menu_kb(), parse_mode=ParseMode.HTML)
            return await cq.answer()

        if data == "auto:add_ch":
            _AWAITING_INPUT[user.id] = {"step": "add_channel"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:menu")]])
            await cq.message.edit_text(
                "<b>➕ Add Monitored Channel</b>\n\n"
                "Send the <b>Channel ID</b> (e.g. <code>-1001234567890</code>), <code>@username</code>, or forward a message from the channel.\n\n"
                "Make sure the bot is added to the channel with permission to read posts.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:manual":
            _AWAITING_INPUT[user.id] = {"step": "manual_input"}
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🎬 Manage Rules", callback_data="auto:list_rules")],
                [InlineKeyboardButton("⬅ Back", callback_data="auto:menu")],
            ])
            await cq.message.edit_text(
                "<b>📝 Add Manual Anime Rule(s) — Unlimited</b>\n\n"
                "Send <b>1 or as many</b> entries as you want in one message:\n\n"
                "<b>Format 1 (Standard):</b>\n"
                "<code>Name: The Ramparts of Ice\nPage Link: https://your-site.com/title/the-ramparts-of-ice</code>\n\n"
                "<b>Format 2 (Bulk Pipe — 1 per line):</b>\n"
                "<code>The Ramparts of Ice | https://your-site.com/title/the-ramparts-of-ice\nSolo Leveling | /title/solo-leveling</code>\n\n"
                "Detection uses <b>captions only</b>. All rules are monitored automatically.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:list_ch" or data.startswith("auto:list_ch:"):
            page_num = 1
            if data.startswith("auto:list_ch:"):
                try:
                    page_num = max(1, int(data.split(":", 2)[2]))
                except ValueError:
                    page_num = 1
            rows = await db.automation_channels.find({}).sort("created_at", -1).to_list(length=None)
            total = len(rows)
            if not rows:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add Channel", callback_data="auto:add_ch")],
                    [InlineKeyboardButton("⬅ Back", callback_data="auto:menu")],
                ])
                await cq.message.edit_text("No monitored channels added yet.", reply_markup=kb)
                return await cq.answer()
            per_page = 8
            total_pages = max(1, (total + per_page - 1) // per_page)
            page_num = min(page_num, total_pages)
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
            await cq.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(btns), parse_mode=ParseMode.HTML)
            return await cq.answer()

        if data.startswith("auto:ch_all:"):
            val = data.split(":", 2)[2] == "1"
            await db.automation_channels.update_many({}, {"$set": {"enabled": val}})
            await cq.answer(f"All channels {'enabled' if val else 'paused'}")
            cq.data = "auto:list_ch:1"
            return await cb_automation(client, cq)

        if data.startswith("auto:rep_ch:"):
            cid = int(data.split(":", 2)[2])
            _AWAITING_INPUT[user.id] = {"step": "replace_channel", "old_channel_id": cid}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:list_ch")]])
            await cq.message.edit_text(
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
                new_val = not bool(doc.get("enabled", True))
                await db.automation_channels.update_one({"channel_id": cid}, {"$set": {"enabled": new_val}})
            await cq.answer("Updated!")
            cq.data = f"auto:list_ch:{pnum}"
            return await cb_automation(client, cq)

        if data.startswith("auto:del_ch:"):
            parts = data.split(":")
            cid = int(parts[2])
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            await db.automation_channels.delete_one({"channel_id": cid})
            await cq.answer("Channel removed")
            cq.data = f"auto:list_ch:{pnum}"
            return await cb_automation(client, cq)

        if data == "auto:search_rule":
            _AWAITING_INPUT[user.id] = {"step": "search_rule"}
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:list_rules")]])
            await cq.message.edit_text(
                "<b>🔍 Search Manual Rules</b>\n\n"
                "Send part of the <b>Anime Name</b> or <b>Page Slug</b> to find rules instantly for Replace / Toggle / Delete.\n"
                "Send /cancel to abort.",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:rules_all:1" or data == "auto:rules_all:0":
            val = data.endswith(":1")
            await db.automation_rules.update_many({}, {"$set": {"enabled": val}})
            await cq.answer(f"All rules {'enabled' if val else 'paused'}")
            cq.data = "auto:list_rules:1"
            return await cb_automation(client, cq)

        if data == "auto:del_all_rules":
            cnt = await db.automation_rules.count_documents({})
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(f"✅ Yes, Delete All ({cnt})", callback_data="auto:del_all_rules_confirm"),
                    InlineKeyboardButton("✖ Cancel", callback_data="auto:list_rules"),
                ]
            ])
            await cq.message.edit_text(
                f"<b>⚠️ Delete ALL Manual Rules?</b>\n\n"
                f"This will remove all <code>{cnt}</code> saved rules from automation (your catalog pages will NOT be deleted).",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data == "auto:del_all_rules_confirm":
            res = await db.automation_rules.delete_many({})
            await cq.answer(f"Deleted {res.deleted_count} rules", show_alert=True)
            cq.data = "auto:list_rules:1"
            return await cb_automation(client, cq)

        if data == "auto:list_rules" or data.startswith("auto:list_rules:"):
            page_num = 1
            if data.startswith("auto:list_rules:"):
                try:
                    page_num = max(1, int(data.split(":", 2)[2]))
                except ValueError:
                    page_num = 1
            rows = await db.automation_rules.find({}).sort("created_at", -1).to_list(length=None)
            total = len(rows)
            if not rows:
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add Manual Rule(s)", callback_data="auto:manual")],
                    [InlineKeyboardButton("⬅ Back", callback_data="auto:menu")],
                ])
                await cq.message.edit_text("No manual anime rules added yet.", reply_markup=kb)
                return await cq.answer()
            per_page = 8
            total_pages = max(1, (total + per_page - 1) // per_page)
            page_num = min(page_num, total_pages)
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
                lines.append(f"• {'✅' if en else '⏸'} <b>{nm}</b> → <code>/title/{html.escape(slug)}</code> (Added: {cnt}, Last: {last})")
                btns.append([
                    InlineKeyboardButton(f"{'⏸' if en else '▶'} {_safe_short_label(raw_nm, 14)}", callback_data=f"auto:tog_rule:{rid}:{page_num}"),
                    InlineKeyboardButton("✏️ Replace", callback_data=f"auto:rep_rule:{rid}"),
                    InlineKeyboardButton("🗑 Del", callback_data=f"auto:del_rule:{rid}:{page_num}"),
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
            await cq.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(btns), parse_mode=ParseMode.HTML)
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
            await cq.answer("Rule toggled")
            cq.data = f"auto:list_rules:{pnum}"
            return await cb_automation(client, cq)

        if data.startswith("auto:rep_rule:"):
            from bson import ObjectId
            rid = data.split(":", 2)[2]
            try:
                doc = await db.automation_rules.find_one({"_id": ObjectId(rid)})
            except Exception:
                doc = None
            if not doc:
                return await cq.answer("Rule not found", show_alert=True)
            _AWAITING_INPUT[user.id] = {
                "step": "manual_replace",
                "rule_id": rid,
                "old_name": str(doc.get("name") or ""),
                "old_link": str(doc.get("page_link") or f"/title/{doc.get('slug') or ''}"),
                "old_slug": str(doc.get("slug") or ""),
            }
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="auto:list_rules")]])
            await cq.message.edit_text(
                f"<b>✏️ Replace Manual Rule</b>\n"
                f"Current: <b>{html.escape(str(doc.get('name') or ''))}</b> → <code>/title/{html.escape(str(doc.get('slug') or ''))}</code>\n\n"
                "Send new <b>Name</b>, new <b>Page Link</b>, or both:\n"
                "<code>Name: New Anime Name\nPage Link: https://your-site.com/title/new-anime-slug</code>\n"
                "<i>Tip: Sending only one field keeps the other unchanged.</i>\n\n"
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
            await cq.answer("Rule deleted" if deleted else "Rule not found")
            cq.data = f"auto:list_rules:{pnum}"
            return await cb_automation(client, cq)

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
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🎬 All Rules", callback_data="auto:list_rules")]]),
                    parse_mode=ParseMode.HTML,
                )
            lines = [f"<b>🔍 Search Results for</b> <code>{html.escape(q)}</code> ({len(rows)} found)\n"]
            btns = []
            for r in rows[:10]:
                rid = str(r.get("_id"))
                slug = str(r.get("slug") or "")
                raw_nm = str(r.get("name") or slug)
                en = bool(r.get("enabled", True))
                lines.append(f"• {'✅' if en else '⏸'} <b>{html.escape(raw_nm)}</b> → <code>/title/{html.escape(slug)}</code>")
                btns.append([
                    InlineKeyboardButton(f"{'⏸' if en else '▶'} {_safe_short_label(raw_nm, 14)}", callback_data=f"auto:tog_rule:{rid}:1"),
                    InlineKeyboardButton("✏️ Replace", callback_data=f"auto:rep_rule:{rid}"),
                    InlineKeyboardButton("🗑 Del", callback_data=f"auto:del_rule:{rid}:1"),
                ])
            btns.append([InlineKeyboardButton("🎬 All Rules", callback_data="auto:list_rules")])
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
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📢 Channels", callback_data="auto:list_ch")]]),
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
                "Incoming videos/documents matching your Manual rules will be detected by <b>caption only</b>.",
                reply_markup=_main_menu_kb(),
                parse_mode=ParseMode.HTML,
            )

        if step == "manual_replace":
            from bson import ObjectId
            name_m = re.search(r"^\s*name\s*[:\-]\s*(.+)$", raw, re.IGNORECASE | re.MULTILINE)
            link_m = re.search(r"^\s*(?:page\s*link|link|url)\s*[:\-]\s*(\S+)$", raw, re.IGNORECASE | re.MULTILINE)
            pipe_entries = parse_manual_rule_entries(raw) if not (name_m or link_m) else []
            if pipe_entries:
                name, page_link = pipe_entries[0]
            else:
                name = name_m.group(1).strip() if name_m else str(state.get("old_name") or "")
                page_link = link_m.group(1).strip() if link_m else str(state.get("old_link") or "")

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
            # Prevent unique index conflict if (slug, norm_name) already exists on a different rule
            clash = await db.automation_rules.find_one({"slug": slug, "norm_name": norm_name, "_id": {"$ne": oid}})
            if clash:
                await db.automation_rules.delete_one({"_id": oid})
                await db.automation_rules.update_one(
                    {"_id": clash["_id"]},
                    {"$set": {"name": name, "page_link": page_link, "enabled": True, "added_by": user.id, "updated_at": now_dt}},
                )
            else:
                await db.automation_rules.update_one(
                    {"_id": oid},
                    {
                        "$set": {
                            "name": name,
                            "norm_name": norm_name,
                            "slug": slug,
                            "page_link": page_link,
                            "enabled": True,
                            "added_by": user.id,
                            "updated_at": now_dt,
                        }
                    },
                )
            return await message.reply(
                f"✅ <b>Manual Rule Replaced</b>\n"
                f"• <b>Name:</b> {html.escape(name)}\n"
                f"• <b>Page Slug:</b> <code>/title/{html.escape(slug)}</code>\n"
                f"• <b>Mode:</b> Caption-only detection (watch links only)",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🎬 Manage Rules", callback_data="auto:list_rules")],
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
            for name, page_link in entries:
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
                await db.automation_rules.update_one(
                    {"slug": slug, "norm_name": norm_name},
                    {
                        "$set": {
                            "name": name,
                            "norm_name": norm_name,
                            "slug": slug,
                            "page_link": page_link,
                            "enabled": True,
                            "added_by": user.id,
                            "updated_at": now_dt,
                        },
                        "$setOnInsert": {"created_at": now_dt, "added_count": 0},
                    },
                    upsert=True,
                )
                saved.append((name, slug))

            if saved:
                _AWAITING_INPUT.pop(user.id, None)
            lines = []
            if saved:
                lines.append(f"✅ <b>Saved {len(saved)} Manual Rule(s)</b> (ALL monitored automatically):")
                for nm, sl in saved[:15]:
                    lines.append(f"• <b>{html.escape(nm)}</b> → <code>/title/{html.escape(sl)}</code>")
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
                    [InlineKeyboardButton("🎬 Manage Rules", callback_data="auto:list_rules")],
                    [InlineKeyboardButton("➕ Add More", callback_data="auto:manual"), InlineKeyboardButton("⬅ Menu", callback_data="auto:menu")],
                ]),
                parse_mode=ParseMode.HTML,
            )

    @bot.on_message(filters.channel & (filters.document | filters.video), group=25)
    async def monitor_automation_channels(client, message):
        # Run strictly in the background so other bot operations are never blocked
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
