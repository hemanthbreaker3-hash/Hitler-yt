from __future__ import annotations

import asyncio
import datetime
import logging
import re
import time
from typing import Optional

from cbgram.enums import ChatMemberStatus
from cbgram.types import InlineKeyboardButton
from cbgram.errors import UserNotParticipant, ChatAdminRequired, ChannelPrivate
from app.utils.button_build import build_button, tg_bot_api_call

from app.database.connection import settings, db

logger = logging.getLogger(__name__)

ACTIVE = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER,
}

_BANNED_VALUES = {"banned", "kicked", "chatmemberstatus.banned", "chatmemberstatus.kicked"}
_CHAT_META_CACHE: dict[str, tuple[float, str, Optional[str], str]] = {}
_CHAT_META_TTL = 600.0
_JOIN_REQ_COL = db.fsub_join_requests


def _chat_ref(value):
    """Normalize a numeric chat ID, @username, or t.me chat URL."""
    if isinstance(value, int):
        return value
    raw = str(value or "").strip()
    if not raw:
        return None
    raw = raw.split("?", 1)[0].rstrip("/")
    if "t.me/" in raw:
        part = raw.split("t.me/", 1)[1].split("/", 1)[0]
        if part.startswith("+"):
            return None
        raw = part
    if raw.startswith("@"):
        return raw
    try:
        return int(raw)
    except (TypeError, ValueError):
        return "@" + raw if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", raw) else None


def invalidate_fsub_meta_cache(channel_id=None) -> None:
    """Clear cached invite links/titles so join-mode switches apply immediately."""
    if channel_id is None:
        _CHAT_META_CACHE.clear()
        return
    _CHAT_META_CACHE.pop(str(channel_id), None)


def is_banned_fsub_result(body: str, rows: list | None = None) -> bool:
    """True when an FSub check result represents an explicit channel ban."""
    if rows:
        return False
    low = (body or "").lower()
    return "you are banned" in low or "banned from a required channel" in low


async def get_fsub_modes() -> dict[str, str]:
    """Return mapping of str(chat_id) -> 'direct' | 'request' from runtime settings."""
    try:
        runtime = await db.site_settings.find_one({"_id": "runtime"}, {"runtime_fsub_modes": 1}) or {}
        raw = runtime.get("runtime_fsub_modes") or {}
        if isinstance(raw, dict):
            return {
                str(k): ("request" if str(v).strip().lower() == "request" else "direct")
                for k, v in raw.items()
            }
    except Exception as e:
        logger.debug("runtime fsub modes read failed: %s", e)
    return {}


async def set_fsub_channel_mode(channel_id, mode: str) -> str:
    """Set a channel's FSub join mode ('direct' or 'request') and clear its cached link."""
    norm_mode = "request" if str(mode or "").strip().lower() == "request" else "direct"
    key = str(channel_id).strip()
    await db.site_settings.update_one(
        {"_id": "runtime"},
        {"$set": {f"runtime_fsub_modes.{key}": norm_mode}},
        upsert=True,
    )
    invalidate_fsub_meta_cache(key)
    return norm_mode


async def record_fsub_join_request(chat_id: int, user_id: int) -> None:
    """Record a user's pending join request for a private request-mode FSub channel."""
    try:
        await _JOIN_REQ_COL.update_one(
            {"_id": f"{int(chat_id)}:{int(user_id)}"},
            {
                "$set": {
                    "chat_id": int(chat_id),
                    "user_id": int(user_id),
                    "created_at": datetime.datetime.utcnow(),
                }
            },
            upsert=True,
        )
    except Exception as e:
        logger.debug("record_fsub_join_request failed (%s/%s): %s", chat_id, user_id, e)


async def has_pending_fsub_join_request(channel_id, user_id: int) -> bool:
    """Check if the user has already submitted a join request for this channel."""
    try:
        doc = await _JOIN_REQ_COL.find_one({"_id": f"{channel_id}:{int(user_id)}"}, {"_id": 1})
        if doc:
            return True
    except Exception as e:
        logger.debug("has_pending_fsub_join_request failed (%s/%s): %s", channel_id, user_id, e)
    return False


async def get_all_fsub_channel_ids() -> list[int | str]:
    """Env FORCE_SUB_CHANNELS + runtime_fsub from MongoDB (deduped, stable order)."""
    ids: list[int | str] = []
    seen = set()
    for channel_id in settings.fsub_list:
        ref = _chat_ref(channel_id)
        if ref is not None and str(ref).lower() not in seen:
            ids.append(ref)
            seen.add(str(ref).lower())
    try:
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        for channel_id in runtime.get("runtime_fsub") or []:
            ref = _chat_ref(channel_id)
            if ref is not None and str(ref).lower() not in seen:
                ids.append(ref)
                seen.add(str(ref).lower())
    except Exception as e:
        logger.debug("runtime fsub read failed: %s", e)
    return ids


def _get_fallback_client(client):
    try:
        from app.streamer.manager import session_manager
        primary = getattr(session_manager, "bot_client", None)
        if primary is not None and primary is not client and getattr(primary, "is_connected", False):
            return primary
    except Exception:
        pass
    return None



def _extract_bot_tokens(client, fallback_client) -> list[str]:
    tokens: list[str] = []
    for cand in (
        getattr(client, "_bot_api_token", None),
        getattr(client, "bot_token", None),
        getattr(fallback_client, "_bot_api_token", None),
        getattr(fallback_client, "bot_token", None),
        getattr(settings, "BOT_TOKEN", None),
    ):
        t = str(cand or "").strip()
        if t and ":" in t and t not in tokens:
            tokens.append(t)
    return tokens


async def _bot_api_check_member(bot_token: str, channel_id, user_id: int) -> str | None:
    """Verify channel membership directly via official Telegram Bot API (zero MTProto peer-cache issues)."""
    data = await tg_bot_api_call(
        bot_token,
        "getChatMember",
        {"chat_id": channel_id, "user_id": int(user_id)},
        http_method="GET",
        timeout=10.0,
    )
    if data.get("ok"):
        res = data.get("result") or {}
        st = str(res.get("status") or "").lower()
        if st in ("member", "administrator", "creator"):
            return "active"
        if st in ("kicked", "banned"):
            return "banned"
        if st == "restricted" and bool(res.get("is_member")):
            return "active"
        return "not_member"
    desc = str(data.get("description") or "").lower()
    if "user not found" in desc or "participant" in desc:
        return "not_member"
    return None


async def _bot_api_resolve_chat_meta(bot_token: str, chat_id, join_mode: str = "direct") -> tuple[str | None, str | None]:
    """Fetch chat title & invite link directly via official Telegram Bot API."""
    d_chat = await tg_bot_api_call(bot_token, "getChat", {"chat_id": chat_id}, http_method="GET", timeout=10.0)
    if not d_chat.get("ok"):
        return None, None
    chat = d_chat.get("result") or {}
    raw_title = chat.get("title") or chat.get("first_name")
    uname = chat.get("username")
    title = str(raw_title).strip()[:40] if raw_title else (f"@{uname}" if uname else None)
    link: str | None = None
    if join_mode == "request":
        d_inv = await tg_bot_api_call(
            bot_token,
            "createChatInviteLink",
            {"chat_id": chat_id, "name": "FSUB_REQ", "creates_join_request": True},
            timeout=10.0,
        )
        if d_inv.get("ok"):
            link = str((d_inv.get("result") or {}).get("invite_link") or "") or None
    if not link:
        if uname:
            link = f"https://t.me/{uname}"
        elif chat.get("invite_link"):
            link = str(chat["invite_link"])
        else:
            d_exp = await tg_bot_api_call(bot_token, "exportChatInviteLink", {"chat_id": chat_id}, timeout=10.0)
            if d_exp.get("ok") and d_exp.get("result"):
                link = str(d_exp["result"])
    return title, link


async def _check_single_channel_state(
    client,
    fallback_client,
    channel_id,
    user_id: int,
    join_mode: str = "direct",
) -> str:
    """Single-pass membership check returning 'active', 'banned', or 'missing'.

    Banned status always takes priority, even if the user previously submitted a join request.
    """
    is_not_member = False
    # 1) Official Telegram Bot API getChatMember first (instant, immune to in_memory MTProto peer-cache misses)
    for tok in _extract_bot_tokens(client, fallback_client):
        try:
            api_st = await _bot_api_check_member(tok, channel_id, user_id)
            if api_st == "active":
                return "active"
            if api_st == "banned":
                return "banned"
            if api_st == "not_member":
                is_not_member = True
                break
        except Exception:
            continue
    if is_not_member:
        if join_mode == "request" and await has_pending_fsub_join_request(channel_id, user_id):
            return "active"
        return "missing"

    # 2) Fallback to cbgram MTProto client
    for cli in (client, fallback_client):
        if cli is None:
            continue
        try:
            member = await cli.get_chat_member(channel_id, user_id)
            status = getattr(member, "status", None)
            if status in ACTIVE:
                return "active"
            st_val = str(getattr(status, "value", status)).lower()
            if st_val in _BANNED_VALUES:
                return "banned"
            if st_val in ("restricted", "chatmemberstatus.restricted") and bool(getattr(member, "is_member", False)):
                return "active"
            is_not_member = True
            break
        except UserNotParticipant:
            is_not_member = True
            break
        except (ChatAdminRequired, ChannelPrivate) as e:
            if cli is client and fallback_client is not None:
                continue
            logger.error(
                "FSUB ERROR: cannot verify %s in %s (%s). The bot must be an administrator in this force-subscribe channel.",
                user_id, channel_id, e,
            )
            return "missing"
        except Exception as e:
            if cli is client and fallback_client is not None:
                continue
            logger.debug("fsub check %s/%s: %s", channel_id, user_id, e)
            return "missing"

    if is_not_member and join_mode == "request":
        if await has_pending_fsub_join_request(channel_id, user_id):
            return "active"
    return "missing"


async def _check_single_channel(
    client,
    fallback_client,
    channel_id,
    user_id: int,
    join_mode: str = "direct",
) -> bool:
    """Boolean compatibility wrapper around _check_single_channel_state."""
    state = await _check_single_channel_state(
        client, fallback_client, channel_id, user_id, join_mode=join_mode
    )
    return state == "active"


async def _check_channels_states(
    client,
    user_id: int,
    channels: list[int | str],
    modes: dict[str, str] | None = None,
) -> tuple[list[int | str], list[int | str]]:
    """Concurrently check all channels once, returning (missing_ids, banned_ids)."""
    if not channels:
        return [], []
    if modes is None:
        modes = await get_fsub_modes()
    fallback = _get_fallback_client(client)
    states = await asyncio.gather(
        *(
            _check_single_channel_state(
                client,
                fallback,
                cid,
                user_id,
                join_mode=modes.get(str(cid), "direct"),
            )
            for cid in channels
        ),
        return_exceptions=True,
    )
    missing: list[int | str] = []
    banned: list[int | str] = []
    for cid, state in zip(channels, states):
        if state == "active":
            continue
        missing.append(cid)
        if state == "banned":
            banned.append(cid)
    return missing, banned


async def get_banned_fsub_channels(client, user_id: int) -> list[int | str]:
    """Return configured channels where Telegram explicitly reports this user as banned."""
    channels = await get_all_fsub_channel_ids()
    _, banned = await _check_channels_states(client, user_id, channels)
    return banned


async def get_missing_fsub_channels(client, user_id: int) -> list[int | str]:
    """Return channel/group IDs the user has not joined yet (checked concurrently)."""
    channels = await get_all_fsub_channel_ids()
    missing, _ = await _check_channels_states(client, user_id, channels)
    return missing


async def is_user_fsubbed(client, user_id: int) -> bool:
    channels = await get_all_fsub_channel_ids()
    if not channels:
        return True
    missing, banned = await _check_channels_states(client, user_id, channels)
    return len(missing) == 0 and len(banned) == 0


async def _resolve_chat_meta(client, chat_id, join_mode: str = "direct") -> tuple[str, Optional[str]]:
    key = str(chat_id)
    now = time.monotonic()
    cached = _CHAT_META_CACHE.get(key)
    if cached and (now - cached[0]) < _CHAT_META_TTL and cached[3] == join_mode:
        return cached[1], cached[2]

    fallback = _get_fallback_client(client)
    title = f"Channel {chat_id}"
    link: Optional[str] = None

    # 1) Official Telegram Bot API getChat / createChatInviteLink first
    for tok in _extract_bot_tokens(client, fallback):
        try:
            api_title, api_link = await _bot_api_resolve_chat_meta(tok, chat_id, join_mode=join_mode)
            if api_title:
                title = api_title
            if api_link:
                link = api_link
                _CHAT_META_CACHE[key] = (now, title, link, join_mode)
                return title, link
        except Exception:
            continue

    # 2) Fallback to cbgram MTProto client
    for cli in (client, fallback):
        if cli is None:
            continue
        try:
            chat = await cli.get_chat(chat_id)
            raw_title = getattr(chat, "title", None) or getattr(chat, "first_name", None)
            uname = getattr(chat, "username", None)
            if raw_title:
                title = str(raw_title).strip()[:40]
            elif uname:
                title = f"@{uname}"

            if join_mode == "request":
                if hasattr(cli, "create_chat_invite_link"):
                    try:
                        inv = await cli.create_chat_invite_link(
                            chat_id,
                            name="FSUB_REQ",
                            creates_join_request=True,
                        )
                        link = str(getattr(inv, "invite_link", None) or getattr(inv, "link", None) or "") or None
                    except Exception as req_err:
                        logger.debug("create_chat_invite_link(request) failed for %s: %s", chat_id, req_err)

            if not link:
                if uname:
                    link = f"https://t.me/{uname}"
                elif getattr(chat, "invite_link", None):
                    link = str(chat.invite_link)
                if not link and hasattr(cli, "create_chat_invite_link"):
                    try:
                        inv = await cli.create_chat_invite_link(chat_id, name="FSUB")
                        link = str(getattr(inv, "invite_link", None) or getattr(inv, "link", None) or "") or None
                    except Exception:
                        pass
                if not link and hasattr(cli, "export_chat_invite_link"):
                    try:
                        link = str(await cli.export_chat_invite_link(chat_id) or "") or None
                    except Exception:
                        pass
            if link:
                break
        except Exception as e:
            logger.debug("resolve_chat_meta %s via %s failed: %s", chat_id, type(cli).__name__, e)

    if not link and settings.UPDATE_CHANNEL_URL:
        link = settings.UPDATE_CHANNEL_URL

    _CHAT_META_CACHE[key] = (now, title, link, join_mode)
    return title, link


async def resolve_chat_title(client, chat_id) -> str:
    title, _ = await _resolve_chat_meta(client, chat_id)
    return title


async def resolve_chat_invite_link(client, chat_id, join_mode: str = "direct") -> Optional[str]:
    _, link = await _resolve_chat_meta(client, chat_id, join_mode=join_mode)
    return link


async def check_fsub_status(
    client,
    user_id: int,
    *,
    include_try_again: bool = True,
    payload_code: str | None = None,
) -> tuple[bool, list, str]:
    """Single-pass FSub check returning (is_subscribed, inline_keyboard_rows, message_text)."""
    channels = await get_all_fsub_channel_ids()
    if not channels:
        return True, [], ""

    modes = await get_fsub_modes()
    missing, banned = await _check_channels_states(client, user_id, channels, modes=modes)
    if not missing and not banned:
        return True, [], ""

    if banned:
        metas = await asyncio.gather(
            *(_resolve_chat_meta(client, cid, join_mode="direct") for cid in banned),
            return_exceptions=True,
        )
        banned_lines = []
        for cid, meta in zip(banned, metas):
            if isinstance(meta, Exception):
                banned_lines.append(f"• `Channel {cid}`")
            else:
                title, _ = meta
                banned_lines.append(f"• **{title}** (`{cid}`)")
        body = (
            "⛔ **You are banned from a required channel.**\n\n"
            "You cannot access this bot while this ban is active.\n"
            + "\n".join(banned_lines)
            + "\n\nPlease contact the channel administrators to request an unban. "
            "Access remains blocked until the ban is lifted."
        )
        return False, [], body

    metas = await asyncio.gather(
        *(_resolve_chat_meta(client, cid, join_mode=modes.get(str(cid), "direct")) for cid in missing)
    )
    entries: list[tuple[str, str]] = []
    lines: list[str] = []
    has_request_mode = False
    for cid, (title, link) in zip(missing, metas):
        mode = modes.get(str(cid), "direct")
        if mode == "request":
            has_request_mode = True
            lines.append(f"• **{title}** (`{cid}`) — _Request to Join_")
            label = f"📩 Request: {title}"
        else:
            lines.append(f"• **{title}** (`{cid}`)")
            label = f"📢 Join {title}"
        if link:
            if len(label) > 64:
                label = label[:61] + "…"
            entries.append((label, link))

    if not entries and settings.UPDATE_CHANNEL_URL:
        entries.append(("📢 Join Updates Channel", settings.UPDATE_CHANNEL_URL))

    cb_data = f"fsub:check:{payload_code}" if payload_code else "fsub:check"
    rows: list[list] = []
    i = 0
    while i < len(entries):
        pair = entries[i : i + 2]
        rows.append([build_button(lab, url=url) for lab, url in pair])
        i += 2
    if include_try_again and rows:
        rows.append([build_button("🔄 Try Again", callback_data=cb_data)])

    listed = "\n".join(lines)
    instruction = (
        "> Join or send a join request to **all** required channels/groups below, then tap **Try Again**."
        if has_request_mode
        else "> Join **all** required channels/groups below, then tap **Try Again**."
    )
    body = (
        "🔒 **Access Restricted**\n\n"
        f"{instruction}\n\n"
        f"{listed}"
    )
    return False, rows, body


async def get_fsub_invite_buttons(client, user_id: int, *, include_try_again: bool = True, payload_code: str | None = None) -> list:
    _, rows, _ = await check_fsub_status(client, user_id, include_try_again=include_try_again, payload_code=payload_code)
    return rows


async def fsub_restriction_text(client, user_id: int) -> str:
    _, _, body = await check_fsub_status(client, user_id, include_try_again=False)
    if not body:
        return "🔒 **Access Restricted**\n\n> Please join the required channel(s), then tap **Try Again**."
    return body


async def check_custom_fsub_status(
    client,
    user_id: int,
    raw_channels: list,
    callback_data: str = "miniapp:fsub:check",
) -> tuple[bool, list[list[InlineKeyboardButton]], str]:
    """Check membership against a custom list of channel/group refs (for /miniapp FSub)."""
    channels: list[int | str] = []
    seen = set()
    for cid in raw_channels or []:
        ref = _chat_ref(cid)
        if ref is not None and str(ref).lower() not in seen:
            channels.append(ref)
            seen.add(str(ref).lower())
    if not channels:
        return True, [], ""

    modes = await get_fsub_modes()
    missing, banned = await _check_channels_states(client, user_id, channels, modes=modes)
    if not missing and not banned:
        return True, [], ""

    if banned:
        metas = await asyncio.gather(
            *(_resolve_chat_meta(client, cid, join_mode="direct") for cid in banned),
            return_exceptions=True,
        )
        banned_lines = []
        for cid, meta in zip(banned, metas):
            if isinstance(meta, Exception):
                banned_lines.append(f"• <code>{cid}</code>")
            else:
                title, _ = meta
                banned_lines.append(f"• <b>{title}</b> (<code>{cid}</code>)")
        return False, [], (
            "⛔ <b>You are banned from a required channel.</b>\n\n"
            "Access remains blocked until the channel administrators lift the ban.\n"
            + "\n".join(banned_lines)
        )

    metas = await asyncio.gather(
        *(_resolve_chat_meta(client, cid, join_mode=modes.get(str(cid), "direct")) for cid in missing),
        return_exceptions=True,
    )
    rows: list[list[InlineKeyboardButton]] = []
    has_request_mode = False
    for cid, meta in zip(missing, metas):
        mode = modes.get(str(cid), "direct")
        if mode == "request":
            has_request_mode = True
        if isinstance(meta, Exception):
            title, link = f"Channel {cid}", settings.UPDATE_CHANNEL_URL or None
        else:
            title, link = meta
        if link:
            prefix = "📩 Request: " if mode == "request" else "📢 Join "
            rows.append([build_button(f"{prefix}{title}", url=link)])
    rows.append([build_button("🔄 Try Again / I Joined", callback_data=callback_data)])
    action_text = "join or send a join request to" if has_request_mode else "join"
    body = (
        "🔒 <b>Join Required to Open Website</b>\n\n"
        f"Please {action_text} the {len(missing)} required channel/group(s) below first, "
        "then tap <b>🔄 Try Again / I Joined</b> to unlock the Website Mini App."
    )
    return False, rows, body
