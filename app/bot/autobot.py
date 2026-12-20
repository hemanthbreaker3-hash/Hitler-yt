"""Independent group-search bots managed through /autobot."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import difflib
import hashlib
import html
import logging
import re
import secrets
import time
from typing import Callable

from cbgram import Client, filters
from cbgram.enums import ParseMode
from cbgram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.database.connection import db, settings

logger = logging.getLogger(__name__)
_COLLECTION = db.autobot_bots
_PENDING_ADDS: set[int] = set()

_TOKEN_RE = re.compile(r"^\d{6,15}:[A-Za-z0-9_-]{30,}$")
_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "in", "on", "to", "for", "is", "are",
    "was", "were", "be", "with", "at", "by", "from", "this", "that", "it",
    "hi", "hello", "hey", "ok", "okay", "yes", "no", "bro", "thanks", "thank",
    "you", "me", "my", "please", "pls", "plz", "good", "morning", "night",
}

# Shared lightweight cache of ONLY (title, slug) pairs across all autobots.
_TITLE_CACHE_TTL = 60.0
_title_cache_docs: list[tuple[str, str, str, set[str]]] = []
_title_cache_ts: float = 0.0
_title_cache_lock = asyncio.Lock()

# Bounded per-bot choice map size to prevent unbounded memory growth.
_MAX_CHOICES_PER_BOT = 4000
_MAX_RESULT_BUTTONS = 40
_ADMIN_CHECK_TTL = 60.0
_BOTS_PER_MENU_PAGE = 8


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()


def _meaningful_tokens(norm_text: str) -> set[str]:
    return {t for t in norm_text.split() if len(t) >= 2 and t not in _STOPWORDS}


def _score(query_norm: str, query_tokens: set[str], title_norm: str, title_tokens: set[str]) -> float:
    if not query_norm or not title_norm:
        return 0.0
    if query_norm == title_norm:
        return 1.0
    # Phrase substring match on page title only.
    if len(query_norm) >= 3 and re.search(rf"(?<![a-z0-9]){re.escape(query_norm)}(?![a-z0-9])", title_norm):
        return 0.96
    if len(query_norm) >= 3 and query_norm in title_norm:
        return 0.91
    if len(title_norm) >= 4 and len(query_norm) <= len(title_norm) + 24 and title_norm in query_norm:
        return 0.89

    # Meaningful token overlap (avoids noisy single-word stopword matches).
    if query_tokens and title_tokens:
        common = query_tokens & title_tokens
        if common:
            q_cov = len(common) / len(query_tokens)
            t_cov = len(common) / len(title_tokens)
            if len(query_tokens) == 1:
                if q_cov == 1.0 and len(next(iter(common))) >= 3:
                    return 0.86
            elif q_cov >= 0.75:
                return 0.78 + 0.12 * min(q_cov, t_cov)

    # Strict fuzzy ratio only for reasonably long queries so casual chat stays silent.
    if len(query_norm) >= 5 and len(title_norm) >= 4:
        ratio = difflib.SequenceMatcher(None, query_norm, title_norm).ratio()
        if ratio >= 0.76:
            return ratio
    return 0.0


async def _get_catalog_titles() -> list[tuple[str, str, str, set[str]]]:
    """Return cached list of (title, slug, title_norm, title_tokens). ONLY title & slug are queried."""
    global _title_cache_docs, _title_cache_ts
    now = time.monotonic()
    if _title_cache_docs and (now - _title_cache_ts) < _TITLE_CACHE_TTL:
        return _title_cache_docs
    async with _title_cache_lock:
        now = time.monotonic()
        if _title_cache_docs and (now - _title_cache_ts) < _TITLE_CACHE_TTL:
            return _title_cache_docs
        cursor = db.catalog_pages.find(
            {"title": {"$exists": True, "$type": "string"}},
            {"_id": 0, "title": 1, "slug": 1},
        )
        raw_docs = await cursor.to_list(length=10000)
        parsed: list[tuple[str, str, str, set[str]]] = []
        seen_slugs: set[str] = set()
        for doc in raw_docs:
            title = str(doc.get("title") or "").strip()
            slug = str(doc.get("slug") or "").strip()
            if not title or not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            t_norm = _norm(title)
            if not t_norm:
                continue
            parsed.append((title, slug, t_norm, _meaningful_tokens(t_norm)))
        _title_cache_docs = parsed
        _title_cache_ts = now
        return _title_cache_docs


def invalidate_title_cache() -> None:
    global _title_cache_ts
    _title_cache_ts = 0.0


def _store_choice(choice_map: OrderedDict[str, str], slug: str) -> str:
    key = secrets.token_hex(5)
    choice_map[key] = slug
    choice_map.move_to_end(key)
    while len(choice_map) > _MAX_CHOICES_PER_BOT:
        choice_map.popitem(last=False)
    return key


class AutoBotManager:
    def __init__(self):
        self.clients: dict[str, Client] = {}
        self.token_by_id: dict[str, str] = {}
        self.slug_choices: dict[str, OrderedDict[str, str]] = {}
        self.admin_chat_cache: dict[str, dict[int, tuple[float, bool]]] = {}
        self.lock = asyncio.Lock()

    async def _build_client(self, token: str, bot_id: str) -> tuple[Client, object]:
        client = Client(
            name=f"autobot_{bot_id}",
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            bot_token=token,
            in_memory=True,
            workers=4,
            max_concurrent_transmissions=4,
        )
        choice_map: OrderedDict[str, str] = OrderedDict()
        admin_cache: dict[int, tuple[float, bool]] = {}
        self.slug_choices[bot_id] = choice_map
        self.admin_chat_cache[bot_id] = admin_cache
        me_id_holder = {"id": int(bot_id) if bot_id.isdigit() else 0}

        async def _is_bot_group_admin(c, chat_id: int) -> bool:
            now = time.monotonic()
            cached = admin_cache.get(chat_id)
            if cached and (now - cached[0]) < _ADMIN_CHECK_TTL:
                return cached[1]
            try:
                uid = me_id_holder["id"]
                if not uid:
                    me_obj = await c.get_me()
                    uid = int(me_obj.id)
                    me_id_holder["id"] = uid
                member = await c.get_chat_member(chat_id, uid)
                status = str(getattr(getattr(member, "status", ""), "value", getattr(member, "status", ""))).lower()
                is_admin = any(x in status for x in ("administrator", "owner", "creator"))
                admin_cache[chat_id] = (now, is_admin)
                return is_admin
            except Exception as exc:
                logger.debug("Autobot admin check failed (%s/%s): %s", bot_id, chat_id, exc)
                admin_cache[chat_id] = (now, False)
                return False

        @client.on_message(filters.group & filters.text & ~filters.regex(r"^/"))
        async def group_search(c, message):
            try:
                sender = getattr(message, "from_user", None)
                if sender is not None and getattr(sender, "is_bot", False):
                    return
                query = (message.text or "").strip()
                if not query or len(query) > 120:
                    return
                q_norm = _norm(query)
                if len(q_norm) < 2 or q_norm in _STOPWORDS:
                    return
                q_tokens = _meaningful_tokens(q_norm)
                if not q_tokens and len(q_norm) < 4:
                    return

                chat_id = message.chat.id
                if not await _is_bot_group_admin(c, chat_id):
                    return

                # Search ONLY catalog page titles (never descriptions, groups, or filenames).
                entries = await _get_catalog_titles()
                if not entries:
                    return

                matches: list[tuple[float, str, str]] = []
                for title, slug, t_norm, t_tokens in entries:
                    sc = _score(q_norm, q_tokens, t_norm, t_tokens)
                    if sc >= 0.76:
                        matches.append((sc, title, slug))

                if not matches:
                    return  # Strictly silent when no matching page title is found.

                matches.sort(key=lambda x: (-x[0], x[1].casefold()))
                rows = []
                shown = matches[:_MAX_RESULT_BUTTONS]
                for _, title, slug in shown:
                    key = _store_choice(choice_map, slug)
                    label = title if len(title) <= 60 else title[:59] + "…"
                    rows.append([InlineKeyboardButton(text=label, callback_data=f"absel:{key}")])

                header = (
                    f"<b>Matching titles ({len(matches)}):</b>\nSelect a title to trigger auto-update:"
                    if len(matches) <= _MAX_RESULT_BUTTONS
                    else f"<b>Matching titles ({len(matches)} found, showing top {_MAX_RESULT_BUTTONS}):</b>\nSelect a title to trigger auto-update:"
                )
                await message.reply_text(
                    header,
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(rows),
                    quote=True,
                )
            except Exception as exc:
                logger.warning("Autobot group search failed (%s): %s", bot_id, exc)

        @client.on_callback_query(filters.regex(r"^absel:[a-f0-9]{10}$"))
        async def select_page(c, callback):
            try:
                key = (callback.data or "").split(":", 1)[1]
                slug = choice_map.get(key)
                if not slug:
                    return await callback.answer("This result has expired. Search again.", show_alert=True)
                page = await db.catalog_pages.find_one({"slug": slug})
                if not page:
                    return await callback.answer("Page no longer exists.", show_alert=True)

                await callback.answer("Triggering /autoubdate channels…")
                from app.utils.autoupdate import broadcast_autoupdate

                # Try primary bot client first (client=None -> session_manager.bot_client + BOT_TOKEN);
                # if nothing was posted, fall back to this autobot client in case it is the channel admin.
                sent = await broadcast_autoupdate(page, client=None, force=True)
                if sent == 0:
                    sent = await broadcast_autoupdate(page, client=c, force=True)

                safe_title = html.escape(str(page.get("title") or slug))
                if sent > 0:
                    await callback.message.reply_text(
                        f"✅ Update sent for <b>{safe_title}</b>.\n"
                        f"Channel posts sent: <b>{sent}</b>",
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    await callback.message.reply_text(
                        f"⚠️ Triggered update for <b>{safe_title}</b>, but <b>0</b> channel posts were sent.\n"
                        "Check that channels are configured in /autoubdate and the bot has Post Messages permission.",
                        parse_mode=ParseMode.HTML,
                    )
            except Exception as exc:
                logger.exception("Autobot page selection failed (%s): %s", bot_id, exc)
                try:
                    await callback.answer("Could not trigger the update. Check bot logs.", show_alert=True)
                except Exception:
                    pass

        await client.start()
        me = await client.get_me()
        me_id_holder["id"] = int(me.id)
        return client, me

    async def add(self, token: str, added_by: int) -> dict:
        token = (token or "").strip()
        if not _TOKEN_RE.fullmatch(token):
            raise ValueError("Invalid bot token format. Copy the exact token from @BotFather.")

        # Validate token live through Telegram before saving or launching.
        probe = Client(
            name=f"autobot_validate_{hashlib.sha1(token.encode()).hexdigest()[:10]}",
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            bot_token=token,
            in_memory=True,
            workers=1,
        )
        await probe.start()
        try:
            me = await probe.get_me()
            if not me or not getattr(me, "id", 0) or not getattr(me, "is_bot", True):
                raise ValueError("Telegram returned an invalid bot identity.")
            bot_id = str(me.id)
            username = str(getattr(me, "username", "") or "")
        finally:
            try:
                await probe.stop()
            except Exception:
                pass

        async with self.lock:
            existing = await _COLLECTION.find_one({"bot_id": bot_id})
            if existing and bot_id in self.clients:
                raise ValueError(f"@{existing.get('username') or username or bot_id} is already running.")
            client, me = await self._build_client(token, bot_id)
            await _COLLECTION.update_one(
                {"bot_id": bot_id},
                {
                    "$set": {
                        "bot_id": bot_id,
                        "username": getattr(me, "username", "") or username,
                        "token": token,
                        "added_by": int(added_by),
                        "active": True,
                    }
                },
                upsert=True,
            )
            self.clients[bot_id] = client
            self.token_by_id[bot_id] = token
            return {"bot_id": bot_id, "username": getattr(me, "username", "") or username}

    async def remove(self, bot_id: str) -> bool:
        bid = str(bot_id).strip()
        async with self.lock:
            client = self.clients.pop(bid, None)
            self.token_by_id.pop(bid, None)
            self.slug_choices.pop(bid, None)
            self.admin_chat_cache.pop(bid, None)
            if client:
                try:
                    await client.stop()
                except Exception:
                    logger.exception("Failed stopping autobot %s", bid)
            result = await _COLLECTION.delete_one({"bot_id": bid})
            return bool(result.deleted_count or client)

    async def restore(self) -> None:
        docs = await _COLLECTION.find({"active": True}).to_list(length=None)
        for doc in docs:
            bid = str(doc.get("bot_id") or "").strip()
            token = str(doc.get("token") or "").strip()
            if not bid or not token or bid in self.clients:
                continue
            try:
                client, _ = await self._build_client(token, bid)
                self.clients[bid] = client
                self.token_by_id[bid] = token
                logger.info("Restored autobot %s (@%s)", bid, doc.get("username") or "")
            except Exception as exc:
                logger.warning("Could not restore autobot %s: %s", bid, exc)

    async def stop_all(self) -> None:
        async with self.lock:
            items = list(self.clients.items())
            self.clients.clear()
            self.token_by_id.clear()
            self.slug_choices.clear()
            self.admin_chat_cache.clear()
        for bid, client in items:
            try:
                await client.stop()
            except Exception:
                logger.debug("Error stopping autobot %s during shutdown", bid)


autobot_manager = AutoBotManager()


async def _render_menu(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    docs = await _COLLECTION.find(
        {},
        {"bot_id": 1, "username": 1, "active": 1},
    ).to_list(length=None)
    docs.sort(key=lambda d: str(d.get("username") or d.get("bot_id") or "").lower())

    total = len(docs)
    total_pages = max(1, (total + _BOTS_PER_MENU_PAGE - 1) // _BOTS_PER_MENU_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * _BOTS_PER_MENU_PAGE
    chunk = docs[start : start + _BOTS_PER_MENU_PAGE]

    running_count = sum(1 for d in docs if str(d.get("bot_id")) in autobot_manager.clients)
    lines = [
        "<b>🤖 Autobot Manager</b>",
        f"Configured bots: <b>{total}</b>  |  Running: <b>{running_count}</b>",
    ]
    if total == 0:
        lines.append("\nNo autobots added yet. Tap <b>➕ Add Bot</b> to connect one.")

    rows = [[InlineKeyboardButton("➕ Add Bot", callback_data="autobot:add")]]
    for doc in chunk:
        bid = str(doc.get("bot_id") or "")
        uname_raw = str(doc.get("username") or bid)
        uname = html.escape(uname_raw)
        is_running = bid in autobot_manager.clients
        dot = "🟢" if is_running else "🔴"
        lines.append(f"{dot} @{uname} · <code>{html.escape(bid)}</code>")
        btn_label = f"🗑 Remove @{uname_raw}"
        if len(btn_label) > 60:
            btn_label = btn_label[:59] + "…"
        rows.append([InlineKeyboardButton(btn_label, callback_data=f"autobot:del:{bid}:{page}")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ Prev", callback_data=f"autobot:page:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"autobot:page:{page}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶️", callback_data=f"autobot:page:{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data=f"autobot:page:{page}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def register_autobot_admin_handlers(bot):
    @bot.on_message(filters.command("autobot") & filters.private)
    async def autobot_command(client, message):
        user = message.from_user
        if not user or not _is_admin(user.id):
            return await message.reply_text("🚫 Admins only.")
        text, markup = await _render_menu(0)
        await message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    @bot.on_callback_query(filters.regex(r"^autobot:(add|cancel|refresh|page:\d+|del:\d+(?::\d+)?)$"))
    async def autobot_callback(client, callback):
        user = callback.from_user
        if not user or not _is_admin(user.id):
            return await callback.answer("Admins only", show_alert=True)
        action = (callback.data or "").split(":", 1)[1]

        if action == "add":
            _PENDING_ADDS.add(user.id)
            await callback.answer("Send a bot token")
            return await callback.message.edit_text(
                "<b>🔑 Add Autobot</b>\n\n"
                "Send the bot token from <b>@BotFather</b>.\n"
                "It will be validated live with Telegram, saved securely, and started automatically.\n\n"
                "Your token message will be deleted immediately after reading.",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("✖ Cancel", callback_data="autobot:cancel")]]
                ),
            )

        if action == "cancel":
            _PENDING_ADDS.discard(user.id)
            await callback.answer("Cancelled")
            text, markup = await _render_menu(0)
            return await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

        if action == "refresh":
            await callback.answer("Refreshed")
            text, markup = await _render_menu(0)
            return await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

        if action.startswith("page:"):
            try:
                page = int(action.split(":", 1)[1])
            except ValueError:
                page = 0
            await callback.answer()
            text, markup = await _render_menu(page)
            return await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

        if action.startswith("del:"):
            parts = action.split(":")
            bid = parts[1]
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            removed = await autobot_manager.remove(bid)
            await callback.answer("Bot removed" if removed else "Bot not found", show_alert=True)
            text, markup = await _render_menu(page)
            return await callback.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def handle_autobot_token_input(message, user, is_admin: Callable[[int], bool]) -> bool:
    if not user or user.id not in _PENDING_ADDS or not is_admin(user.id):
        return False
    raw = (message.text or "").strip()
    if raw.lower() in ("/cancel", "cancel"):
        _PENDING_ADDS.discard(user.id)
        await message.reply_text("Autobot setup cancelled.")
        return True

    _PENDING_ADDS.discard(user.id)
    try:
        await message.delete()
    except Exception:
        pass

    status = await message.reply_text("⏳ Validating token and starting bot…")
    try:
        result = await autobot_manager.add(raw, user.id)
        uname = html.escape(str(result.get("username") or result.get("bot_id") or ""))
        bid = html.escape(str(result.get("bot_id") or ""))
        text, markup = await _render_menu(0)
        await status.edit_text(
            f"✅ <b>Autobot started:</b> @{uname} (<code>{bid}</code>)\n\n"
            "Promote this bot to <b>Administrator</b> in any group where it should search website titles.\n\n"
            + text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
        )
    except Exception as exc:
        logger.warning("Autobot add failed: %s", exc)
        await status.edit_text(
            f"❌ <b>Could not add bot:</b> {html.escape(str(exc))}\n\n"
            "Run /autobot to try again.",
            parse_mode=ParseMode.HTML,
        )
    return True


def _is_admin(user_id: int) -> bool:
    from app.bot.main import _is_admin_user
    return _is_admin_user(user_id)
