"""Telegram /edutbuttons (alias /editbuttons) command: view, paginate, and delete catalog page groups & buttons directly via bot."""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from bson import ObjectId
from pyrogram import filters
from pyrogram.enums import ParseMode
from app.utils.button_build import (
    build_button as InlineKeyboardButton,
    build_markup as InlineKeyboardMarkup,
)

logger = logging.getLogger(__name__)

# In-memory prompt state keyed by admin user_id
_AWAITING_PAGE: dict[int, bool] = {}
# Last deleted group per (admin_user_id, page_oid) for 1-tap Undo
_LAST_DELETED: dict[tuple[int, str], dict[str, Any]] = {}


def _safe_short(text: str, limit: int = 18) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return (s[: limit - 1] + "…") if len(s) > limit else s


def extract_slug_from_link(url: str) -> Optional[str]:
    """Extract catalog page slug from URL or /title/<slug> path."""
    raw = str(url or "").strip()
    if not raw:
        return None
    if raw.startswith("/title/"):
        slug = raw[len("/title/"):].split("?")[0].split("#")[0].strip("/")
        return slug or None
    try:
        parsed = urlparse(raw)
        path = (parsed.path or "").strip("/")
        m = re.match(r"^(?:title|movies?|series|anime|show|page)/([^/?#]+)$", path, re.IGNORECASE)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return None


async def _safe_edit(message, text: str, reply_markup=None, parse_mode=ParseMode.HTML) -> None:
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return
        raise


async def _find_matching_pages(db, query: str) -> list[dict[str, Any]]:
    raw = (query or "").strip()
    if not raw:
        return []

    slug = extract_slug_from_link(raw)
    if slug:
        doc = await db.catalog_pages.find_one({"slug": slug})
        if doc:
            return [doc]

    # Exact slug match if user typed raw slug
    doc_exact = await db.catalog_pages.find_one({"slug": raw.lower()})
    if doc_exact:
        return [doc_exact]

    # Regex search across title, name, slug (unlimited matches, capped at 40 for picker)
    esc = re.escape(raw)
    docs = await db.catalog_pages.find({
        "$or": [
            {"title": {"$regex": esc, "$options": "i"}},
            {"name": {"$regex": esc, "$options": "i"}},
            {"slug": {"$regex": esc, "$options": "i"}},
        ]
    }).sort("updated_at", -1).to_list(length=40)
    return docs


async def _render_page_picker(target, pages: list[dict[str, Any]], query: str, page_num: int = 1, is_edit: bool = False) -> None:
    total = len(pages)
    per_page = 8
    total_pages = max(1, (total + per_page - 1) // per_page)
    page_num = max(1, min(page_num, total_pages))
    slice_pages = pages[(page_num - 1) * per_page : page_num * per_page]

    lines = [f"<b>📚 Multiple Pages Found for</b> <code>{html.escape(query[:60])}</code> ({total})\nSelect a page:"]
    btns = []
    for p in slice_pages:
        oid = str(p["_id"])
        title = str(p.get("title") or p.get("name") or p.get("slug") or "Untitled")
        gcount = len(p.get("groups") or [])
        btns.append([InlineKeyboardButton(f"📄 {_safe_short(title, 26)} ({gcount} grp)", callback_data=f"eb:pg:{oid}:1")])
    btns.append([InlineKeyboardButton("✖ Close", callback_data="eb:close")])
    markup = InlineKeyboardMarkup(btns)
    text = "\n".join(lines)
    if is_edit:
        await _safe_edit(target, text, reply_markup=markup, parse_mode=ParseMode.HTML)
    else:
        await target.reply(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def _render_groups_view(target, db, oid_str: str, user_id: int, page_num: int = 1, is_edit: bool = True) -> None:
    try:
        page = await db.catalog_pages.find_one({"_id": ObjectId(oid_str)})
    except Exception:
        page = None

    if not page:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Find Another Page", callback_data="eb:ask")]])
        msg = "❌ Catalog page not found."
        return await (_safe_edit(target, msg, reply_markup=kb) if is_edit else target.reply(msg, reply_markup=kb))

    title = str(page.get("title") or page.get("name") or page.get("slug") or "Untitled")
    slug = str(page.get("slug") or "")
    groups = [g for g in (page.get("groups") or []) if isinstance(g, dict)]
    total = len(groups)

    btns = []
    if total == 0:
        lines = [
            f"<b>🧩 Edit Buttons — {html.escape(title)}</b>",
            f"Slug: <code>/title/{html.escape(slug)}</code>\n",
            "<i>No groups found on this page.</i>",
        ]
    else:
        per_page = 8
        total_pages = max(1, (total + per_page - 1) // per_page)
        page_num = max(1, min(page_num, total_pages))
        start = (page_num - 1) * per_page
        slice_groups = groups[start : start + per_page]

        lines = [
            f"<b>🧩 Edit Buttons — {html.escape(title)}</b>",
            f"Slug: <code>/title/{html.escape(slug)}</code> • Groups: <code>{total}</code> • Page {page_num}/{total_pages}\n",
            "Tap <b>🗑 Del</b> to remove a group instantly, or tap the group name to inspect/delete individual buttons:",
        ]
        for offset, g in enumerate(slice_groups):
            g_idx = start + offset
            g_name = str(g.get("name") or f"Group {g_idx + 1}")
            b_cnt = len(g.get("buttons") or [])
            box = str(g.get("box") or "watch")
            lines.append(f"• <b>{html.escape(g_name)}</b> — {b_cnt} btn(s) [{html.escape(box)}]")
            btns.append([
                InlineKeyboardButton(f"📂 {_safe_short(g_name, 18)} ({b_cnt})", callback_data=f"eb:vb:{oid_str}:{g_idx}:1"),
                InlineKeyboardButton("🗑 Del", callback_data=f"eb:dg:{oid_str}:{g_idx}:{page_num}"),
            ])

        nav = []
        if page_num > 1:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"eb:pg:{oid_str}:{page_num - 1}"))
        if page_num < total_pages:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"eb:pg:{oid_str}:{page_num + 1}"))
        if nav:
            btns.append(nav)

    # 1-tap Undo if admin just deleted a group on this page
    if (user_id, oid_str) in _LAST_DELETED:
        last_g = _LAST_DELETED[(user_id, oid_str)]["group"]
        btns.append([InlineKeyboardButton(f"↩ Undo Delete ({_safe_short(last_g.get('name') or 'group', 16)})", callback_data=f"eb:ug:{oid_str}")])

    action_row = [InlineKeyboardButton("🔄 Refresh", callback_data=f"eb:pg:{oid_str}:{page_num}")]
    if total > 0:
        action_row.append(InlineKeyboardButton("🗑 Delete All", callback_data=f"eb:da:{oid_str}"))
    btns.append(action_row)
    btns.append([
        InlineKeyboardButton("🔍 Another Page", callback_data="eb:ask"),
        InlineKeyboardButton("✖ Close", callback_data="eb:close"),
    ])

    markup = InlineKeyboardMarkup(btns)
    text = "\n".join(lines)
    if is_edit:
        await _safe_edit(target, text, reply_markup=markup, parse_mode=ParseMode.HTML)
    else:
        await target.reply(text, reply_markup=markup, parse_mode=ParseMode.HTML)


async def _render_group_buttons_view(target, db, oid_str: str, g_idx: int, page_num: int = 1) -> None:
    try:
        page = await db.catalog_pages.find_one({"_id": ObjectId(oid_str)})
    except Exception:
        page = None
    if not page:
        return await _safe_edit(target, "❌ Catalog page not found.")

    groups = list(page.get("groups") or [])
    if g_idx < 0 or g_idx >= len(groups) or not isinstance(groups[g_idx], dict):
        return await _render_groups_view(target, db, oid_str, 0, 1, is_edit=True)

    g = groups[g_idx]
    g_name = str(g.get("name") or f"Group {g_idx + 1}")
    buttons = list(g.get("buttons") or [])
    total = len(buttons)
    per_page = 8
    total_pages = max(1, (total + per_page - 1) // per_page)
    page_num = max(1, min(page_num, total_pages))
    start = (page_num - 1) * per_page
    slice_btns = buttons[start : start + per_page]

    lines = [
        f"<b>📂 Group: {html.escape(g_name)}</b> ({total} button(s))",
        f"Page {page_num}/{total_pages}\n",
    ]
    kb_rows = []
    if not slice_btns:
        lines.append("<i>No buttons inside this group.</i>")
    else:
        for offset, b in enumerate(slice_btns):
            b_idx = start + offset
            b_name = str((b.get("name") or b.get("text") or f"Button {b_idx + 1}") if isinstance(b, dict) else f"Button {b_idx + 1}")
            lines.append(f"• {html.escape(b_name)}")
            kb_rows.append([
                InlineKeyboardButton(f"🗑 Delete: {_safe_short(b_name, 22)}", callback_data=f"eb:db:{oid_str}:{g_idx}:{b_idx}:{page_num}")
            ])

    nav = []
    if page_num > 1:
        nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"eb:vb:{oid_str}:{g_idx}:{page_num - 1}"))
    if page_num < total_pages:
        nav.append(InlineKeyboardButton("Next ▶", callback_data=f"eb:vb:{oid_str}:{g_idx}:{page_num + 1}"))
    if nav:
        kb_rows.append(nav)

    kb_rows.append([
        InlineKeyboardButton("🗑 Delete Entire Group", callback_data=f"eb:dg:{oid_str}:{g_idx}:1"),
        InlineKeyboardButton("⬅ Groups", callback_data=f"eb:pg:{oid_str}:1"),
    ])
    await _safe_edit(target, "\n".join(lines), reply_markup=InlineKeyboardMarkup(kb_rows), parse_mode=ParseMode.HTML)


def register_editbuttons_handlers(bot, *, db, is_admin_user) -> None:
    """Attach /edutbuttons (and /editbuttons alias) handlers to Pyrogram bot."""

    @bot.on_message(filters.command(["edutbuttons", "editbuttons"]) & filters.private)
    async def cmd_editbuttons(client, message):
        user = message.from_user
        if not user or not is_admin_user(user.id):
            return await message.reply("⛔ Admin only command.")

        parts = (message.text or "").split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else ""
        if not query:
            _AWAITING_PAGE[user.id] = True
            return await message.reply(
                "<b>🧩 Edit Buttons</b>\n\n"
                "Send the <b>Page Link</b> or <b>Name</b> (e.g. <code>https://your-site.com/title/the-ramparts-of-ice</code> or <code>The Ramparts of Ice</code>).\n\n"
                "Send /cancel to abort.",
                parse_mode=ParseMode.HTML,
            )

        _AWAITING_PAGE.pop(user.id, None)
        pages = await _find_matching_pages(db, query)
        if not pages:
            return await message.reply(
                f"❌ No catalog page found for <code>{html.escape(query)}</code>.",
                parse_mode=ParseMode.HTML,
            )
        if len(pages) == 1:
            return await _render_groups_view(message, db, str(pages[0]["_id"]), user.id, 1, is_edit=False)
        return await _render_page_picker(message, pages, query, 1, is_edit=False)

    @bot.on_message(filters.private & ~filters.command(["edutbuttons", "editbuttons"]), group=23)
    async def handle_editbuttons_prompt(client, message):
        user = message.from_user
        if not user or not is_admin_user(user.id):
            return
        if not _AWAITING_PAGE.get(user.id):
            return
        raw = (message.text or message.caption or "").strip()
        if raw.lower() == "/cancel":
            _AWAITING_PAGE.pop(user.id, None)
            return await message.reply("✖ /edutbuttons cancelled.")
        if raw.startswith("/") and not raw.startswith("/title/"):
            return

        _AWAITING_PAGE.pop(user.id, None)
        pages = await _find_matching_pages(db, raw)
        if not pages:
            _AWAITING_PAGE[user.id] = True
            return await message.reply(
                f"❌ No catalog page found for <code>{html.escape(raw)}</code>.\nTry another name/link (or /cancel):",
                parse_mode=ParseMode.HTML,
            )
        if len(pages) == 1:
            return await _render_groups_view(message, db, str(pages[0]["_id"]), user.id, 1, is_edit=False)
        return await _render_page_picker(message, pages, raw, 1, is_edit=False)

    @bot.on_callback_query(filters.regex(r"^eb:"))
    async def cb_editbuttons(client, cq):
        user = cq.from_user
        if not user or not is_admin_user(user.id):
            return await cq.answer("Admin only", show_alert=True)
        data = cq.data or ""

        if data == "eb:close":
            _AWAITING_PAGE.pop(user.id, None)
            try:
                await cq.message.delete()
            except Exception:
                pass
            return await cq.answer()

        if data == "eb:ask":
            _AWAITING_PAGE[user.id] = True
            await _safe_edit(
                cq.message,
                "<b>🧩 Edit Buttons</b>\n\nSend the <b>Page Link</b> or <b>Name</b> to manage its groups.\nSend /cancel to abort.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✖ Close", callback_data="eb:close")]]),
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data.startswith("eb:pg:"):
            parts = data.split(":")
            oid_str = parts[2]
            pnum = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 1
            await _render_groups_view(cq.message, db, oid_str, user.id, pnum, is_edit=True)
            return await cq.answer()

        if data.startswith("eb:dg:"):
            parts = data.split(":")
            oid_str = parts[2]
            g_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
            pnum = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 1
            try:
                page = await db.catalog_pages.find_one({"_id": ObjectId(oid_str)})
            except Exception:
                page = None
            if not page:
                return await cq.answer("Page not found", show_alert=True)
            groups = list(page.get("groups") or [])
            if g_idx < 0 or g_idx >= len(groups):
                await _render_groups_view(cq.message, db, oid_str, user.id, pnum, is_edit=True)
                return await cq.answer("Group already removed")
            removed = groups.pop(g_idx)
            _LAST_DELETED[(user.id, oid_str)] = {"group": removed, "index": g_idx}
            await db.catalog_pages.update_one(
                {"_id": page["_id"]},
                {"$set": {"groups": groups, "updated_at": datetime.now(timezone.utc)}},
            )
            await _render_groups_view(cq.message, db, oid_str, user.id, pnum, is_edit=True)
            return await cq.answer(f"Deleted: {_safe_short(removed.get('name') or 'group', 20)}")

        if data.startswith("eb:ug:"):
            oid_str = data.split(":", 2)[2]
            saved = _LAST_DELETED.pop((user.id, oid_str), None)
            if not saved:
                return await cq.answer("Nothing to undo", show_alert=True)
            try:
                page = await db.catalog_pages.find_one({"_id": ObjectId(oid_str)})
            except Exception:
                page = None
            if not page:
                return await cq.answer("Page not found", show_alert=True)
            groups = list(page.get("groups") or [])
            ins_idx = min(int(saved.get("index", len(groups))), len(groups))
            groups.insert(ins_idx, saved["group"])
            await db.catalog_pages.update_one(
                {"_id": page["_id"]},
                {"$set": {"groups": groups, "updated_at": datetime.now(timezone.utc)}},
            )
            await _render_groups_view(cq.message, db, oid_str, user.id, 1, is_edit=True)
            return await cq.answer("Restored group!")

        if data.startswith("eb:vb:"):
            parts = data.split(":")
            oid_str = parts[2]
            g_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            pnum = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 1
            await _render_group_buttons_view(cq.message, db, oid_str, g_idx, pnum)
            return await cq.answer()

        if data.startswith("eb:db:"):
            parts = data.split(":")
            oid_str = parts[2]
            g_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else -1
            b_idx = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else -1
            pnum = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 1
            try:
                page = await db.catalog_pages.find_one({"_id": ObjectId(oid_str)})
            except Exception:
                page = None
            if not page:
                return await cq.answer("Page not found", show_alert=True)
            groups = list(page.get("groups") or [])
            if 0 <= g_idx < len(groups) and isinstance(groups[g_idx], dict):
                buttons = list(groups[g_idx].get("buttons") or [])
                if 0 <= b_idx < len(buttons):
                    buttons.pop(b_idx)
                    groups[g_idx]["buttons"] = buttons
                    await db.catalog_pages.update_one(
                        {"_id": page["_id"]},
                        {"$set": {"groups": groups, "updated_at": datetime.now(timezone.utc)}},
                    )
            await _render_group_buttons_view(cq.message, db, oid_str, g_idx, pnum)
            return await cq.answer("Button deleted")

        if data.startswith("eb:da:"):
            oid_str = data.split(":", 2)[2]
            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ Yes, Delete All Groups", callback_data=f"eb:dac:{oid_str}"),
                    InlineKeyboardButton("✖ Cancel", callback_data=f"eb:pg:{oid_str}:1"),
                ]
            ])
            await _safe_edit(
                cq.message,
                "<b>⚠️ Delete ALL Groups on this page?</b>\n\nThis clears all episode/quality groups from the page (the page itself stays intact).",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if data.startswith("eb:dac:"):
            oid_str = data.split(":", 2)[2]
            try:
                await db.catalog_pages.update_one(
                    {"_id": ObjectId(oid_str)},
                    {"$set": {"groups": [], "updated_at": datetime.now(timezone.utc)}},
                )
                _LAST_DELETED.pop((user.id, oid_str), None)
            except Exception:
                pass
            await _render_groups_view(cq.message, db, oid_str, user.id, 1, is_edit=True)
            return await cq.answer("All groups deleted", show_alert=True)
