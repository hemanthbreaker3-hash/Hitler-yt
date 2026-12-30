from __future__ import annotations

import asyncio
import time
import datetime
import html
import logging
import os
import mimetypes
import httpx
import secrets
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from cbgram import Client, filters, enums
from cbgram.enums import ParseMode
from cbgram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, CallbackQuery, BotCommand

from app.utils.button_build import (
    build_button,
    build_button as _cbtn,
    build_markup,
    build_markup as _build_colored_markup,
    normalize_btn_style as _normalize_btn_style,
    parse_button_lines as _parse_button_lines,
    send_colored_message as _send_bot_api_colored,
    install_bot_api_colored_buttons,
    serialize_inline_keyboard,
    tg_bot_api_call,
)

from app.database.connection import (
    files_col,
    users_col,
    settings_col,
    settings,
    db,
    get_active_cloudflare_url,
    get_admin_base_url,
    get_active_vercel_website_url,
    get_active_website_url,
    get_watch_page_base_url,
)
from app.admin.auth import make_password_hash
from app.cms import rewrite_all_stored_catalog_buttons
from app.models.schemas import FileMetadata, User
from app.streamer.manager import session_manager
from app.utils.ngrok_tunnel import _extract_tunnel_url_from_logs, apply_auto_cloudflare_url
from app.utils.helpers import (
    generate_short_code,
    format_bytes,
    is_trycloudflare_url,
    is_duckdns_url,
    is_vercel_url,
    normalize_public_base_url,
    extract_short_code_from_media_url,
    extract_any_playable_short_code,
    filestore_deep_link,
)
from app.utils.fsub import is_user_fsubbed, get_fsub_invite_buttons, fsub_restriction_text, check_fsub_status, is_banned_fsub_result, get_all_fsub_channel_ids, get_fsub_modes, set_fsub_channel_mode, record_fsub_join_request
from app.utils.rate_limit import check_rate_limit
from app.utils.proxies import (
    clear_all_proxies,
    delete_proxies,
    list_working_proxies,
    mask_proxy_display,
    parse_proxies_bulk,
    prune_dead_proxies,
    save_working_proxies,
    verify_proxies_batch,
)
from app.utils.media_tools import (
    cleanup_dir,
    download_message_media,
    generate_sample_video,
    generate_screenshots,
    make_work_dir,
    local_tg_stream_url,
)
from app.utils.mediainfo_fmt import extract_mediainfo, format_output
from app.bot.autobot import autobot_manager, register_autobot_admin_handlers, handle_autobot_token_input
import io
import json
import zipfile
import shutil
from typing import Optional

logger = logging.getLogger(__name__)

# Tracks admin user IDs currently waiting to send bot token(s) after clicking [➕ Add Bot Token] in /addbots
_awaiting_bot_token_admins: set[int] = set()
_awaiting_proxy_admins: set[int] = set()
_BOT_TOKEN_PATTERN = re.compile(r"\d{6,16}:[A-Za-z0-9_-]{30,60}")
_awaiting_shortener: dict[int, str] = {}
_shortener_draft: dict[int, dict] = {}
_awaiting_link_admins: set[int] = set()

# /addgroups state: user_id -> {"page_slug": str, "box": "watch"|"download"}
_awaiting_addgroups: dict[int, dict] = {}
_awaiting_mixbatch: dict[int, dict] = {}
_pending_changeposter: dict[str, dict] = {}

# Short tokens for callback_data (Telegram limit 64 bytes) -> page slug
# token is ~8 hex chars so callback stays well under the limit even with long slugs
_addgroups_slug_tokens: dict[str, str] = {}

_addgroups_pending_files: dict[str, tuple[str, str]] = {}


def _is_addgroups_text_document(doc) -> bool:
    if not doc:
        return False
    fname = (getattr(doc, "file_name", None) or "").lower().strip()
    mime = (getattr(doc, "mime_type", None) or "").lower().strip()
    fsize = getattr(doc, "file_size", 0) or 0
    if fsize > 5 * 1024 * 1024:
        return False
    if fname.endswith((".txt", ".md", ".csv", ".json", ".list", ".log")):
        return True
    if mime.startswith("text/") or mime in ("application/json", "application/csv"):
        return True
    return False


def _parse_groups_payload(
    text: str,
    box: str = "watch",
    pending_group: dict | None = None,
    pending_button_name: str | None = None,
    last_group: dict | None = None,
) -> tuple[list[dict], int, dict | None, str | None]:
    stripped = (text or "").strip()
    if stripped.startswith(("{", "[")):
        try:
            import json as _json
            data = _json.loads(stripped)
            raw_groups = None
            if isinstance(data, list):
                raw_groups = data
            elif isinstance(data, dict):
                if isinstance(data.get("groups"), list):
                    raw_groups = data["groups"]
                elif box == "download" and isinstance(data.get("download_groups"), list):
                    raw_groups = data["download_groups"]
                elif box == "watch" and isinstance(data.get("watch_groups"), list):
                    raw_groups = data["watch_groups"]
            if isinstance(raw_groups, list):
                parsed_groups: list[dict] = []
                for idx, g in enumerate(raw_groups, 1):
                    if not isinstance(g, dict):
                        continue
                    gname = str(g.get("name") or g.get("title") or f"Group {idx}").strip()
                    btns = []
                    for b in (g.get("buttons") or g.get("links") or []):
                        if not isinstance(b, dict):
                            continue
                        bname = str(b.get("name") or b.get("label") or b.get("title") or ("Watch" if box == "watch" else "Download")).strip()
                        burl = str(b.get("url") or b.get("link") or "").strip()
                        if burl.startswith(("http://", "https://")):
                            btns.append({"name": bname or ("Watch" if box == "watch" else "Download"), "url": burl})
                    if btns:
                        parsed_groups.append({"box": box, "name": gname, "buttons": btns})
                if parsed_groups:
                    return parsed_groups, 0, None, None
        except Exception:
            pass
    return parse_groups_chunk(
        text,
        box=box,
        pending_group=pending_group,
        pending_button_name=pending_button_name,
        last_group=last_group,
    )


async def _ingest_addgroups_text(reply_target: Message, user_id: int, raw: str, source_label: str | None = None):
    state = _awaiting_addgroups.get(user_id) or {}
    page_slug = state.get("page_slug")
    box = state.get("box") or "watch"
    if not page_slug:
        _awaiting_addgroups.pop(user_id, None)
        return await reply_target.reply("Session expired. Reply to a page link with /addgroups again.")
    collected = state.setdefault("groups", [])
    pending_group = state.get("pending_group")
    pending_btn = state.get("pending_button_name")
    last_group = collected[-1] if collected else None

    new_groups, appended_to_last, next_pending_group, next_pending_btn = _parse_groups_payload(
        raw,
        box=box,
        pending_group=pending_group,
        pending_button_name=pending_btn,
        last_group=last_group,
    )
    state["pending_group"] = next_pending_group
    state["pending_button_name"] = next_pending_btn

    if not new_groups and appended_to_last == 0 and next_pending_group is None and not next_pending_btn:
        src_note = f" from `{source_label}`" if source_label else ""
        return await reply_target.reply(
            f"❌ Could not parse any groups or buttons{src_note}.\n\n"
            "Send either:\n"
            "• `1. Group Name` + `Button Name: https://example.com`\n"
            "• Or just `Button Name: https://example.com` (attaches to the previous/default group)\n"
            "• Or upload a `.txt` / `.json` file containing groups and links\n\n"
            "Send `/done` to save collected groups, or `/cancel` to stop."
        )

    collected.extend(new_groups)
    msg_btns = sum(len(g.get("buttons") or []) for g in new_groups) + appended_to_last
    total_btns = sum(len(g.get("buttons") or []) for g in collected)
    notes = []
    if new_groups:
        notes.append(f"`+{len(new_groups)}` group(s)")
    if appended_to_last:
        notes.append(f"`+{appended_to_last}` button(s) added to `{last_group.get('name')}`")
    elif msg_btns:
        notes.append(f"`+{msg_btns}` button(s)")
    if next_pending_group:
        notes.append(f"pending group `{next_pending_group.get('name')}` (send its buttons next)")
    if next_pending_btn:
        notes.append(f"pending button `{next_pending_btn}` (send its URL next)")
    summary = " · ".join(notes) if notes else "updated"
    src_tag = f" from `{source_label}`" if source_label else ""
    return await reply_target.reply(
        f"📥 **Collected** {summary}{src_tag} for `/{page_slug}` (**{box.upper()}**)\n"
        f"📦 Total queued: `{len(collected)}` group(s) · `{total_btns}` button(s)\n\n"
        f"Send more messages or files, or send `/done` to save all to the page."
    )

# /save restore: set of admin user_ids waiting for a backup ZIP
_awaiting_restore: set[int] = set()

# /fspanel await states: user_id -> action
_awaiting_fspanel: dict[int, str] = {}
_awaiting_panel_session: set[int] = set()
_awaiting_autoupdate: dict[int, dict] = {}
_awaiting_button: dict[int, dict] = {}
_pending_button_posts: dict[str, dict] = {}

_awaiting_languages: dict[int, dict] = {}
_LANG_ABBR_MAP = {
    "tel": "Telugu", "te": "Telugu", "telugu": "Telugu",
    "tam": "Tamil", "ta": "Tamil", "tamil": "Tamil",
    "hin": "Hindi", "hi": "Hindi", "hindi": "Hindi",
    "eng": "English", "en": "English", "english": "English",
    "mal": "Malayalam", "ml": "Malayalam", "malayalam": "Malayalam",
    "kan": "Kannada", "kn": "Kannada", "kannada": "Kannada",
    "jap": "Japanese", "jpn": "Japanese", "ja": "Japanese", "japanese": "Japanese",
    "kor": "Korean", "ko": "Korean", "korean": "Korean",
    "spa": "Spanish", "es": "Spanish", "spanish": "Spanish",
    "fre": "French", "fr": "French", "french": "French",
    "ger": "German", "de": "German", "german": "German",
    "chi": "Chinese", "zh": "Chinese", "chinese": "Chinese",
    "ara": "Arabic", "ar": "Arabic", "arabic": "Arabic",
    "ben": "Bengali", "bn": "Bengali", "bengali": "Bengali",
    "mar": "Marathi", "mr": "Marathi", "marathi": "Marathi",
    "pun": "Punjabi", "pa": "Punjabi", "punjabi": "Punjabi",
    "multi": "Multi Audio", "multiaudio": "Multi Audio",
}


def _parse_languages_input(raw: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[,;/|]+", str(raw or "")) if p.strip()]
    out: list[str] = []
    seen = set()
    for p in parts:
        key = re.sub(r"\s+", "", p).lower()
        norm = _LANG_ABBR_MAP.get(key) or p.title()
        nk = norm.lower()
        if nk not in seen:
            seen.add(nk)
            out.append(norm)
    return out


def _extract_page_slug_from_ref(ref: str) -> str:
    s = str(ref or "").strip()
    if not s:
        return ""
    m = re.search(r"/title/([^/?#\s]+)", s)
    if m:
        return m.group(1).strip()
    if s.startswith("http"):
        return s.rstrip("/").split("/")[-1].split("?")[0].strip()
    return s.strip("/").split("?")[0].strip()


def _is_media_message(msg) -> bool:
    """Return True if a Telegram message contains any supported media attachment."""
    if not msg or getattr(msg, "empty", False):
        return False
    return bool(
        getattr(msg, "document", None)
        or getattr(msg, "video", None)
        or getattr(msg, "audio", None)
        or getattr(msg, "animation", None)
        or getattr(msg, "photo", None)
        or getattr(msg, "voice", None)
        or getattr(msg, "video_note", None)
    )


async def _warm_chat_peer(client, chat_ref):
    """Ensure chat_ref (private -100... or @username) is in cbgram's peer cache."""
    try:
        return await client.get_chat(chat_ref)
    except Exception as first_exc:
        # On fresh in_memory=True sessions, private -100... channels may not be in storage yet.
        # Invoking channels.GetChannels with access_hash=0 lets Telegram return the channel if the bot is admin/member.
        if isinstance(chat_ref, int) and chat_ref < -1000000000000:
            raw_cid = int(str(chat_ref)[4:])
            try:
                from cbgram.raw.functions.channels import GetChannels
                from cbgram.raw.types import InputChannel
                res = await client.invoke(GetChannels(id=[InputChannel(channel_id=raw_cid, access_hash=0)]))
                chats = getattr(res, "chats", None) or []
                for ch in chats:
                    ah = getattr(ch, "access_hash", None)
                    if ah is not None and hasattr(client, "storage") and hasattr(client.storage, "update_peers"):
                        try:
                            await client.storage.update_peers([(chat_ref, ah, "channel", None, None)])
                        except Exception:
                            pass
                return await client.get_chat(chat_ref)
            except Exception:
                pass
        raise first_exc


async def _fetch_message_with_fallback(primary_client, chat_ref, msg_id: int):
    """Fetch a Telegram message using primary_client first (warming peer cache), then any connected session."""
    clients_to_try = []
    if primary_client is not None:
        clients_to_try.append(primary_client)
    try:
        if getattr(session_manager, "bot_client", None) is not None and session_manager.bot_client not in clients_to_try:
            clients_to_try.append(session_manager.bot_client)
        for c in (getattr(session_manager, "clients", None) or []):
            if c is not None and getattr(c, "is_connected", True) and c not in clients_to_try:
                clients_to_try.append(c)
    except Exception:
        pass

    last_exc = None
    for idx, cli in enumerate(clients_to_try):
        try:
            resolved_ref = chat_ref
            try:
                chat_obj = await _warm_chat_peer(cli, chat_ref)
                if chat_obj is not None and getattr(chat_obj, "id", None):
                    resolved_ref = chat_obj.id
            except Exception as warm_exc:
                if idx == 0:
                    last_exc = warm_exc
                # Still try get_messages in case peer is already cached or Bot API handles it
            msg = await cli.get_messages(resolved_ref, msg_id)
            if isinstance(msg, list):
                msg = msg[0] if msg else None
            if msg and not getattr(msg, "empty", False):
                return msg
        except Exception as exc:
            if idx == 0 or last_exc is None:
                last_exc = exc
            continue
    if last_exc is not None:
        raise last_exc
    return None


# FileStore secondary bot (when admin sets a different bot token via /filestore)
_filestore_client: Optional[Client] = None
_filestore_client_token: Optional[str] = None
_DEFAULT_FILESTORE_AUTO_DELETE_SECONDS = 5 * 60  # 5 minutes default


async def get_runtime_admins() -> list[int]:
    """Owner + env admins + runtime admins from MongoDB."""
    ids = {int(settings.OWNER_ID)}
    for a in settings.admin_list:
        try:
            ids.add(int(a))
        except Exception:
            pass
    try:
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        for a in runtime.get("runtime_admins") or []:
            try:
                ids.add(int(a))
            except Exception:
                pass
    except Exception:
        pass
    return sorted(ids)


async def get_filestore_auto_delete_seconds() -> int:
    """Seconds before FileStore-delivered messages are deleted (0 = disabled)."""
    try:
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        val = runtime.get("filestore_auto_delete_seconds")
        if val is None:
            return _DEFAULT_FILESTORE_AUTO_DELETE_SECONDS
        return max(0, int(val))
    except Exception:
        return _DEFAULT_FILESTORE_AUTO_DELETE_SECONDS


def _normalize_fsub_ref(value):
    raw = str(value or '').strip()
    if not raw:
        return None
    raw = raw.split('?', 1)[0].rstrip('/')
    if 't.me/' in raw:
        raw = raw.split('t.me/', 1)[1].split('/', 1)[0]
    if raw.startswith('@'):
        return raw
    try:
        return int(raw)
    except ValueError:
        return '@' + raw if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}', raw) else None


async def get_runtime_fsub_ids() -> list[int | str]:
    """Env force-sub channels + runtime fsub list from MongoDB."""
    ids: list[int] = []
    seen = set()
    for cid in settings.fsub_list:
        ref = _normalize_fsub_ref(cid)
        if ref is not None and str(ref) not in seen:
            ids.append(ref)
            seen.add(str(ref))
    try:
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        for cid in runtime.get("runtime_fsub") or []:
            ref = _normalize_fsub_ref(cid)
            if ref is not None and str(ref) not in seen:
                ids.append(ref)
                seen.add(str(ref))
    except Exception:
        pass
    return ids


_autodelete_sweeper_task: asyncio.Task | None = None


async def _delete_msg_any(client, bot_token: str | None, chat_id: int, mid: int) -> None:
    try:
        if client is not None:
            await client.delete_messages(chat_id, mid)
            return
    except Exception:
        pass
    if bot_token:
        try:
            async with httpx.AsyncClient(timeout=10.0) as hc:
                await hc.post(f"https://api.telegram.org/bot{bot_token}/deleteMessage", json={"chat_id": chat_id, "message_id": mid})
        except Exception:
            pass


def _ensure_autodelete_sweeper() -> None:
    global _autodelete_sweeper_task
    if _autodelete_sweeper_task is not None and not _autodelete_sweeper_task.done():
        return

    async def _loop():
        while True:
            try:
                await asyncio.sleep(10)
                now = datetime.datetime.utcnow()
                due = await db.autodelete_queue.find({"delete_at": {"$lte": now}}).to_list(100)
                if not due:
                    continue
                rt = await db.site_settings.find_one({"_id": "runtime"}) or {}
                fs_tok = (rt.get("filestore_bot_token") or "").strip()
                main_tok = (getattr(settings, "BOT_TOKEN", "") or "").strip()
                from app.streamer.manager import session_manager
                main_cli = getattr(session_manager, "bot_client", None)
                for job in due:
                    cid = job.get("chat_id")
                    mid = job.get("message_id")
                    kind = job.get("bot_kind") or "filestore"
                    if cid is not None and mid is not None:
                        cli = _filestore_client if kind == "filestore" and _filestore_client is not None else main_cli
                        tok = fs_tok if kind == "filestore" and fs_tok else main_tok
                        await _delete_msg_any(cli, tok, int(cid), int(mid))
                    await db.autodelete_queue.delete_one({"_id": job["_id"]})
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("autodelete sweeper error: %s", exc)

    try:
        _autodelete_sweeper_task = asyncio.create_task(_loop())
    except Exception:
        pass


async def _auto_delete_messages(client, chat_id: int, message_ids: list[int], delay: int | None = None):
    """Persistently schedule & delete FileStore messages after delay (survives restarts)."""
    if delay is None:
        delay = await get_filestore_auto_delete_seconds()
    if not delay or delay <= 0:
        return
    valid_ids = [int(m) for m in (message_ids or []) if m is not None]
    if not valid_ids:
        return
    is_fs = (_filestore_client is not None and client is _filestore_client)
    bot_kind = "filestore" if is_fs else "main"
    delete_at = datetime.datetime.utcnow() + datetime.timedelta(seconds=int(delay))
    try:
        await db.autodelete_queue.insert_many([
            {"chat_id": int(chat_id), "message_id": mid, "bot_kind": bot_kind, "delete_at": delete_at}
            for mid in valid_ids
        ], ordered=False)
    except Exception:
        pass
    _ensure_autodelete_sweeper()
    try:
        await asyncio.sleep(int(delay))
        rt = await db.site_settings.find_one({"_id": "runtime"}) or {}
        tok = (rt.get("filestore_bot_token") or "").strip() if is_fs else (getattr(settings, "BOT_TOKEN", "") or "").strip()
        for mid in valid_ids:
            await _delete_msg_any(client, tok, int(chat_id), mid)
            try:
                await db.autodelete_queue.delete_many({"chat_id": int(chat_id), "message_id": mid})
            except Exception:
                pass
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.debug("auto-delete failed: %s", e)


def _format_duration_human(seconds: int) -> str:
    """Format a positive duration in seconds into a natural human-readable string."""
    sec = max(0, int(seconds or 0))
    if sec <= 0:
        return "Off"
    parts: list[str] = []
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        parts.append(f"{days} {'day' if days == 1 else 'days'}")
    if hours:
        parts.append(f"{hours} {'hour' if hours == 1 else 'hours'}")
    if mins:
        parts.append(f"{mins} {'minute' if mins == 1 else 'minutes'}")
    if secs:
        parts.append(f"{secs} {'second' if secs == 1 else 'seconds'}")
    return " ".join(parts) if parts else "0 seconds"


async def _send_autodelete_notice(client, user_id: int, reply_to_message: Message | None = None) -> None:
    """If auto-delete is enabled, send one post-delivery notice and schedule it for auto-deletion."""
    delay_sec = await get_filestore_auto_delete_seconds()
    if not delay_sec or delay_sec <= 0:
        return
    dur_txt = _format_duration_human(delay_sec)
    notice_text = (
        "⚠️ <b>Important:</b> Please forward or save all files now — "
        f"these files will be deleted in <b>{html.escape(dur_txt)}</b>."
    )
    notice = None
    try:
        if reply_to_message:
            try:
                notice = await reply_to_message.reply(notice_text, parse_mode=ParseMode.HTML)
            except Exception:
                notice = None
        if notice is None:
            notice = await client.send_message(user_id, notice_text, parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.debug("auto-delete notice failed: %s", exc)
        return
    if getattr(notice, "id", None):
        asyncio.create_task(_auto_delete_messages(client, user_id, [notice.id], delay_sec))


async def _resolve_preferred_base_url() -> str:
    """Return permanent /baseurl override first, then watch/website/tunnel URL for all bots."""
    try:
        admin_url, base_doc, watch_fb, web_fb, cf_fb = await asyncio.gather(
            get_admin_base_url(),
            settings_col.find_one({"key": "base_url"}, {"value": 1}),
            get_watch_page_base_url(),
            get_active_website_url(),
            get_active_cloudflare_url(),
        )
        def _clean_base(val):
            s = str(val or "").strip()
            if not s or s.startswith(("http://localhost", "http://127.0.0.1")):
                return ""
            try:
                return normalize_public_base_url(s).rstrip("/")
            except Exception:
                return s.rstrip("/")

        def _is_tunnel(u):
            low = u.lower()
            return ("trycloudflare.com" in low) or ("ngrok-free.app" in low) or ("ngrok.io" in low)

        # Strictly prefer non-tunnel Base URLs (admin /baseurl -> env BASE_URL -> stored base_url -> watch/web)
        strict_cands = [
            admin_url,
            getattr(settings, "BASE_URL", None),
            (base_doc or {}).get("value"),
            watch_fb,
            web_fb,
            getattr(settings, "WEBSITE_URL", None),
        ]
        for cand in strict_cands:
            u = _clean_base(cand)
            if u and not _is_tunnel(u):
                return u
        for cand in (*strict_cands, cf_fb):
            u = _clean_base(cand)
            if u:
                return u
    except Exception:
        pass
    return ""



# ------------------------------------------------------------------
# Fast in-memory TTL caches for FileStore delivery (strict order, max speed)
# ------------------------------------------------------------------
_FS_CFG_CACHE: dict = {"ts": 0.0, "val": None}
_FS_CFG_TTL = 30.0
_FS_FILE_CACHE: dict[str, tuple[float, dict]] = {}
_FS_FILE_TTL = 300.0
_FS_FILE_MAX = 5000
_FS_BUNDLE_CACHE: dict[str, tuple[float, tuple]] = {}
_FS_BUNDLE_TTL = 120.0
_FS_BUNDLE_MAX = 1000


async def _fs_get_delivery_cfg() -> dict:
    now = time.monotonic()
    cached = _FS_CFG_CACHE.get("val")
    if cached is not None and (now - _FS_CFG_CACHE.get("ts", 0.0)) < _FS_CFG_TTL:
        return cached
    admin_url, runtime, watch_fallback, media_base = await asyncio.gather(
        get_admin_base_url(),
        db.site_settings.find_one({"_id": "runtime"}),
        get_watch_page_base_url(),
        get_active_cloudflare_url(),
    )
    runtime = runtime or {}
    pref_base = await _resolve_preferred_base_url()
    strict_base = (admin_url or "").strip().rstrip("/") or pref_base
    watch_base = strict_base or watch_fallback or media_base
    dl_base = strict_base or watch_base or media_base
    cfg = {
        "watch_base": watch_base or "",
        "dl_base": dl_base or "",
        "downloads_enabled": runtime.get("downloads_enabled", True),
        "streaming_enabled": runtime.get("streaming_enabled", True),
        "fs_username": (runtime.get("filestore_bot_username") or "").strip().lstrip("@"),
    }
    _FS_CFG_CACHE["ts"] = now
    _FS_CFG_CACHE["val"] = cfg
    return cfg


def _fs_cache_file(sc: str, doc: dict) -> None:
    if not sc or not isinstance(doc, dict):
        return
    if len(_FS_FILE_CACHE) >= _FS_FILE_MAX:
        # Evict oldest 10%
        oldest = sorted(_FS_FILE_CACHE.items(), key=lambda kv: kv[1][0])[: max(1, _FS_FILE_MAX // 10)]
        for k, _ in oldest:
            _FS_FILE_CACHE.pop(k, None)
    _FS_FILE_CACHE[sc] = (time.monotonic(), doc)


async def _fs_get_file_cached(short_code: str) -> dict | None:
    sc = str(short_code or "").strip()
    if not sc:
        return None
    now = time.monotonic()
    hit = _FS_FILE_CACHE.get(sc)
    if hit and (now - hit[0]) < _FS_FILE_TTL:
        return hit[1]
    doc = await files_col.find_one({"short_code": sc})
    if doc:
        _fs_cache_file(sc, doc)
    return doc


async def _fs_batch_get_files_ordered(codes: list[str]) -> list[dict]:
    """Fetch all files in ONE Mongo query (plus RAM cache), preserving 100% STRICT input order."""
    ordered_codes = [str(c).strip() for c in codes if str(c).strip()]
    if not ordered_codes:
        return []
    now = time.monotonic()
    result_map: dict[str, dict] = {}
    missing: list[str] = []
    seen_missing: set[str] = set()
    for sc in ordered_codes:
        hit = _FS_FILE_CACHE.get(sc)
        if hit and (now - hit[0]) < _FS_FILE_TTL:
            result_map[sc] = hit[1]
        elif sc not in seen_missing:
            seen_missing.add(sc)
            missing.append(sc)
    if missing:
        try:
            docs = await files_col.find({"short_code": {"$in": missing}}).to_list(length=len(missing))
            for doc in docs:
                sc = str(doc.get("short_code") or "").strip()
                if sc:
                    result_map[sc] = doc
                    _fs_cache_file(sc, doc)
        except Exception as exc:
            logger.debug("_fs_batch_get_files_ordered failed: %s", exc)
    return [result_map[sc] for sc in ordered_codes if sc in result_map]


async def deliver_filestore_file(client, user_id: int, file_data: dict, reply_to_message: Message | None = None) -> bool:
    """
    Deliver the stored Telegram file directly to the user with colored Watch/Download buttons attached (no separate message).
    """
    short_code = file_data.get("short_code") or ""
    fname = file_data.get("filename") or "file"
    file_id = (file_data.get("file_id") or "").strip()
    mime = (file_data.get("mime_type") or "").lower()

    storage_chat = file_data.get("storage_chat_id")
    storage_msg = file_data.get("storage_message_id")
    orig_chat = file_data.get("chat_id")
    orig_msg = file_data.get("message_id")

    candidates: list[tuple[int | str, int]] = []
    seen: set[tuple[int | str, int]] = set()

    def _add(cid, mid):
        if cid is None or mid is None:
            return
        try:
            mid_i = int(mid)
        except (TypeError, ValueError):
            return
        cid_norm: int | str
        if isinstance(cid, str) and cid.strip().startswith("@"):
            cid_norm = cid.strip()
        else:
            try:
                cid_norm = int(cid)
            except (TypeError, ValueError):
                return
        pair = (cid_norm, mid_i)
        if pair not in seen:
            seen.add(pair)
            candidates.append(pair)

    _add(orig_chat, orig_msg)
    _add(storage_chat, storage_msg)
    if settings.CHANNEL_ID and storage_msg is not None:
        _add(settings.CHANNEL_ID, storage_msg)
    if settings.CHANNEL_ID and orig_msg is not None:
        _add(settings.CHANNEL_ID, orig_msg)

    button_rows = []
    try:
        _fs_cfg = await _fs_get_delivery_cfg()
        watch_base = _fs_cfg["watch_base"]
        dl_base = _fs_cfg["dl_base"]
        downloads_enabled = _fs_cfg["downloads_enabled"]
        streaming_enabled = _fs_cfg["streaming_enabled"]
        fs_username = _fs_cfg["fs_username"]

        row1 = []
        if file_data.get("content_type") != "text" and streaming_enabled and watch_base and short_code:
            watch_url = f"{watch_base.rstrip('/')}/watch/{short_code}"
            row1.append(build_button("🍿 Watch Online", url=watch_url, style="primary"))
        if file_data.get("content_type") != "text" and dl_base and short_code:
            if downloads_enabled:
                dl_url = f"{dl_base.rstrip('/')}/dl/{short_code}"
                row1.append(build_button("⚡ Direct Download", url=dl_url, style="success"))
            elif fs_username:
                dl_url = filestore_deep_link(fs_username, short_code)
                row1.append(build_button("📥 Get File in Bot", url=dl_url, style="success"))
        if row1:
            button_rows.append(row1)
    except Exception as e:
        logger.debug("Could not build filestore buttons: %s", e)

    if settings.UPDATE_CHANNEL_URL:
        button_rows.append([build_button("📢 Updates Channel", url=settings.UPDATE_CHANNEL_URL, style="primary")])

    kb = _kb(button_rows) if button_rows else None

    async def _send_by_file_id(fid: str, media_mime: str):
        send_kwargs = {"chat_id": user_id, "caption": f"📂 {fname}"}
        if kb is not None:
            send_kwargs["reply_markup"] = kb
        m = (media_mime or mime or "").lower()
        try:
            if m.startswith("video/") or "video" in m:
                return await client.send_video(video=fid, **send_kwargs)
            if m.startswith("audio/") or "audio" in m:
                return await client.send_audio(audio=fid, **send_kwargs)
            if m.startswith("image/") or "photo" in m:
                try:
                    return await client.send_photo(photo=fid, **send_kwargs)
                except Exception:
                    return await client.send_document(document=fid, **send_kwargs)
            return await client.send_document(document=fid, **send_kwargs)
        except TypeError:
            send_kwargs.pop("reply_markup", None)
            if m.startswith("video/") or "video" in m:
                return await client.send_video(video=fid, **send_kwargs)
            if m.startswith("audio/") or "audio" in m:
                return await client.send_audio(audio=fid, **send_kwargs)
            return await client.send_document(document=fid, **send_kwargs)

    copied = None
    last_err: Exception | None = None

    # Official Telegram Bot API fast path (immune to in_memory MTProto peer-cache misses; supports colored buttons atomically)
    _bot_api_tokens: list[str] = []
    for _tk in (
        getattr(client, "_bot_api_token", None),
        getattr(client, "bot_token", None),
        getattr(settings, "BOT_TOKEN", None),
    ):
        _tks = str(_tk or "").strip()
        if _tks and ":" in _tks and _tks not in _bot_api_tokens:
            _bot_api_tokens.append(_tks)

    _inline_kb_json = serialize_inline_keyboard(kb) if kb is not None else None

    async def _deliver_via_bot_api() -> object | None:
        nonlocal last_err
        from app.utils.button_build import _BotApiMsgProxy
        for _tok in _bot_api_tokens:
            for _fc, _mid in candidates:
                _payload = {"chat_id": user_id, "from_chat_id": _fc, "message_id": int(_mid)}
                if _inline_kb_json:
                    _payload["reply_markup"] = {"inline_keyboard": _inline_kb_json}
                _d = await tg_bot_api_call(_tok, "copyMessage", _payload, timeout=20.0)
                if not _d.get("ok") and _inline_kb_json and "style" in str(_d.get("description") or "").lower():
                    _plain_kb = [[{k: v for k, v in b.items() if k != "style"} for b in r] for r in _inline_kb_json]
                    _payload["reply_markup"] = {"inline_keyboard": _plain_kb}
                    _d = await tg_bot_api_call(_tok, "copyMessage", _payload, timeout=20.0)
                if _d.get("ok"):
                    _res = _d.get("result") or {}
                    _new_mid = _res.get("message_id") if isinstance(_res, dict) else None
                    logger.info("FileStore delivered short_code=%s via Telegram Bot API copyMessage (%s/%s)", short_code, _fc, _mid)
                    return _BotApiMsgProxy(client, _tok, {"message_id": _new_mid} if _new_mid else {}, user_id)
                last_err = RuntimeError(str(_d.get("description") or "Bot API copyMessage failed"))
        # Try Bot API forwardMessage if copyMessage failed (e.g. protected/special media)
        for _tok in _bot_api_tokens:
            for _fc, _mid in candidates:
                _d = await tg_bot_api_call(_tok, "forwardMessage", {"chat_id": user_id, "from_chat_id": _fc, "message_id": int(_mid)}, timeout=20.0)
                if _d.get("ok"):
                    _res = _d.get("result") or {}
                    logger.info("FileStore delivered short_code=%s via Telegram Bot API forwardMessage (%s/%s)", short_code, _fc, _mid)
                    return _BotApiMsgProxy(client, _tok, _res if isinstance(_res, dict) else {}, user_id)
        return None

    try:
        copied = await _deliver_via_bot_api()
    except Exception as _api_e:
        last_err = _api_e

    for from_chat, mid in ([] if copied is not None else candidates):
        # 1) copy
        try:
            try:
                copied = await client.copy_message(
                    chat_id=user_id,
                    from_chat_id=from_chat,
                    message_id=mid,
                    reply_markup=kb,
                )
            except TypeError:
                copied = await client.copy_message(
                    chat_id=user_id,
                    from_chat_id=from_chat,
                    message_id=mid,
                )
            if copied is not None:
                logger.info("FileStore delivered short_code=%s via copy from %s/%s", short_code, from_chat, mid)
                break
        except Exception as e:
            last_err = e
            logger.warning("FileStore copy failed short_code=%s from %s/%s: %s", short_code, from_chat, mid, e)

        # 2) forward
        try:
            if hasattr(client, "forward_messages"):
                copied = await client.forward_messages(
                    chat_id=user_id,
                    from_chat_id=from_chat,
                    message_ids=mid,
                )
                if isinstance(copied, list):
                    copied = copied[0] if copied else None
                if copied is not None:
                    logger.info("FileStore delivered short_code=%s via forward from %s/%s", short_code, from_chat, mid)
                    break
        except Exception as e2:
            last_err = e2
            logger.warning("FileStore forward failed short_code=%s from %s/%s: %s", short_code, from_chat, mid, e2)

        # 3) get_messages -> fresh file_id -> send
        try:
            src = await client.get_messages(from_chat, mid)
            if isinstance(src, list):
                src = src[0] if src else None
            if src and not getattr(src, "empty", False):
                media = (
                    src.document or src.video or src.audio or src.animation
                    or src.voice or src.video_note or src.photo
                )
                if src.photo and isinstance(src.photo, (list, tuple)):
                    media = src.photo[-1]
                live_fid = getattr(media, "file_id", None) if media else None
                live_mime = getattr(media, "mime_type", None) if media else None
                if live_fid:
                    copied = await _send_by_file_id(str(live_fid), live_mime or "")
                    if copied is not None:
                        logger.info("FileStore delivered short_code=%s via live file_id from %s/%s", short_code, from_chat, mid)
                        try:
                            await files_col.update_one(
                                {"short_code": short_code},
                                {"$set": {
                                    "file_id": str(live_fid),
                                    "file_unique_id": str(getattr(media, "file_unique_id", "") or ""),
                                    "mime_type": live_mime or file_data.get("mime_type"),
                                    "chat_id": from_chat,
                                    "message_id": mid,
                                }},
                            )
                        except Exception:
                            pass
                        break
                else:
                    live_txt = (getattr(src, "text", None) or getattr(src, "caption", None) or "").strip()
                    if live_txt:
                        copied = await client.send_message(
                            user_id,
                            live_txt,
                            reply_markup=kb,
                            disable_web_page_preview=True,
                        )
                        if copied is not None:
                            logger.info("FileStore delivered short_code=%s via live text copy from %s/%s", short_code, from_chat, mid)
                            break
        except Exception as e3:
            last_err = e3
            logger.warning("FileStore get_messages/send failed short_code=%s from %s/%s: %s", short_code, from_chat, mid, e3)

        # 4) Fallback to primary bot copy_message when FileStore bot cannot access the source channel
        primary_bot = getattr(session_manager, "bot_client", None)
        if copied is None and primary_bot and primary_bot is not client:
            try:
                copied = await primary_bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=from_chat,
                    message_id=mid,
                    reply_markup=kb,
                )
                if copied is not None:
                    logger.info("FileStore delivered short_code=%s via primary_bot copy from %s/%s", short_code, from_chat, mid)
                    break
            except Exception as e4:
                last_err = e4
                logger.warning("FileStore primary_bot copy failed short_code=%s from %s/%s: %s", short_code, from_chat, mid, e4)

    # Last resort: stored file_id
    if copied is None and file_id:
        try:
            copied = await _send_by_file_id(file_id, mime)
        except Exception as e:
            last_err = e
            try:
                copied = await client.send_document(chat_id=user_id, document=file_id, caption=f"📂 {fname}", reply_markup=kb)
            except Exception as e3:
                last_err = e3

    if copied is None and file_data.get("content_type") == "text" and file_data.get("text_content"):
        try:
            copied = await client.send_message(user_id, str(file_data["text_content"]), reply_markup=kb, disable_web_page_preview=True)
        except Exception as te:
            last_err = te

    if copied is None and file_data.get("external_url"):
        ext_u = str(file_data["external_url"])
        try:
            copied = await client.send_message(
                user_id,
                f"🎬 <b>{html.escape(fname or 'File')}</b>\n\n🔗 <a href=\"{html.escape(ext_u, quote=True)}\">Direct Link</a>",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as ee:
            last_err = ee

    if copied is None:
        detail = str(last_err) if last_err else "no reachable source"
        raise RuntimeError(
            f"Could not deliver file (bot needs access to the source message). "
            f"Tried: {candidates or 'none'}. Last error: {detail}"
        )

    # Attach native Bot API colored buttons directly onto the delivered content (no separate message!)
    if getattr(copied, "id", None) and kb is not None:
        try:
            await client.edit_message_reply_markup(user_id, copied.id, reply_markup=kb)
        except Exception:
            pass

    delay_sec = await get_filestore_auto_delete_seconds()
    if getattr(copied, "id", None) and delay_sec and delay_sec > 0:
        asyncio.create_task(_auto_delete_messages(client, user_id, [copied.id], delay_sec))
    return True


async def deliver_filestore_bundle(client, user_id: int, bundle_token: str, reply_to_message: Message | None = None) -> tuple[int, str | None]:
    """Deliver all files in a combined grp_<token> bundle sequentially, each with buttons attached directly."""
    tok = (bundle_token or "").strip()
    doc = await db.filestore_bundles.find_one({"_id": f"grp:{tok}"}) or await db.filestore_bundles.find_one({"_id": tok})
    codes = list((doc or {}).get("codes") or [])
    if not codes:
        return -1, "Bundle not found or expired."
    delivered = 0
    last_err = None
    for code in codes:
        fdata = await files_col.find_one({"short_code": str(code)})
        if not fdata:
            last_err = f"File {code} missing from database"
            continue
        try:
            await deliver_filestore_file(client, user_id, fdata, reply_to_message=reply_to_message)
            delivered += 1
            pass
        except Exception as exc:
            last_err = str(exc)
            logger.warning("Bundle delivery failed for code=%s: %s", code, exc)
    if delivered > 0:
        await _send_autodelete_notice(client, user_id, reply_to_message=reply_to_message)
    return delivered, last_err



_FS_SEASON_EP_RE = (
    re.compile(r"S0*([0-9]{1,3})[ ._\-]*E(?:p|pisode)?[ ._\-]*0*([0-9]{1,4})", re.I),
    re.compile(r"0*([0-9]{1,3})[ ]*[xX][ ]*0*([0-9]{1,4})"),
    re.compile(r"Season[ ._\-]*0*([0-9]{1,3})[ ._\-]*(?:Episode|Ep|E)[ ._\-]*0*([0-9]{1,4})", re.I),
)
_FS_EP_ONLY_RE = re.compile(r"(?:Episode|Ep)[ ._\-]*0*([0-9]{1,4})", re.I)


def _fs_parse_bundle_sections(groups: list[dict]) -> list[dict]:
    """Organize bundle groups into sorted Season 1, Season 2, ... and Extra sections."""
    seasons: dict[int, list[dict]] = {}
    extras: list[dict] = []
    for g_idx, g in enumerate(groups or []):
        name = str(g.get("name") or f"Group {g_idx + 1}").strip()
        s_num = None
        e_num = None
        for pat in _FS_SEASON_EP_RE:
            m = pat.search(name)
            if m:
                s_num = int(m.group(1))
                e_num = int(m.group(2))
                break
        if s_num is None:
            m_ep = _FS_EP_ONLY_RE.search(name)
            if m_ep:
                s_num = 1
                e_num = int(m_ep.group(1))
        if s_num is not None and s_num > 0 and e_num is not None:
            seasons.setdefault(s_num, []).append({
                "g_idx": g_idx,
                "ep": e_num,
                "label": f"E{e_num:02d}",
                "name": name,
            })
        else:
            short_lbl = name[:10].strip() if len(name) <= 10 else f"#{len(extras) + 1}"
            extras.append({
                "g_idx": g_idx,
                "ep": len(extras) + 1,
                "label": short_lbl,
                "name": name,
            })

    sections: list[dict] = []
    for s_num in sorted(seasons.keys()):
        eps = sorted(seasons[s_num], key=lambda x: (x["ep"], x["g_idx"]))
        sections.append({
            "key": f"s{s_num}",
            "title": f"📺 Season {s_num} ({len(eps)})",
            "short": f"Season {s_num}",
            "style": "primary",
            "items": eps,
        })
    if extras:
        sections.append({
            "key": "extra",
            "title": f"📦 Extra ({len(extras)})",
            "short": "Extra",
            "style": "success",
            "items": extras,
        })
    return sections



def _fs_extract_section_qualities(groups: list[dict], section_items: list[dict] | None = None) -> list[str]:
    """Collect unique quality/switch names available across a section or whole bundle."""
    target_indices = [it["g_idx"] for it in section_items] if section_items is not None else list(range(len(groups)))
    quals: list[str] = []
    seen: set[str] = set()
    for gi in target_indices:
        if gi < 0 or gi >= len(groups):
            continue
        for b in (groups[gi].get("buttons") or []):
            qn = str(b.get("name") or "").strip()
            if not qn:
                continue
            qk = qn.lower()
            if qk not in seen:
                seen.add(qk)
                quals.append(qn)
    return quals


def _fs_build_seasons_kb(tok: str, title: str, sections: list[dict], spage: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    per_page = 12
    total_pages = max(1, (len(sections) + per_page - 1) // per_page)
    spage = max(0, min(spage, total_pages - 1))
    page_items = sections[spage * per_page : (spage + 1) * per_page]

    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for sec in page_items:
        cur_row.append(build_button(sec["title"], callback_data=f"fsnav:sec:{tok}:{sec['key']}:0", style=sec["style"]))
        if len(cur_row) == 2:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    if total_pages > 1:
        nav_row = []
        if spage > 0:
            nav_row.append(build_button("⬅️ Prev", callback_data=f"fsnav:slist:{tok}:{spage - 1}", style="primary"))
        nav_row.append(build_button(f"📄 {spage + 1}/{total_pages}", callback_data="fsnav:noop", style="primary"))
        if spage < total_pages - 1:
            nav_row.append(build_button("Next ➡️", callback_data=f"fsnav:slist:{tok}:{spage + 1}", style="primary"))
        rows.append(nav_row)

    text = (
        f"🎬 <b>{html.escape(title or 'Files')}</b>\n\n"
        "📂 <b>Select Season / Category:</b>"
    )
    return text, _kb(rows)


def _fs_build_episodes_kb(tok: str, title: str, section: dict, epage: int = 0, has_multi_sec: bool = True, groups: list[dict] | None = None) -> tuple[str, InlineKeyboardMarkup]:
    items = section["items"]
    quals = _fs_extract_section_qualities(groups or [], items) if groups else []
    per_page = 30  # 6 rows x 5 buttons per row
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    epage = max(0, min(epage, total_pages - 1))
    page_items = items[epage * per_page : (epage + 1) * per_page]

    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for it in page_items:
        cur_row.append(build_button(it["label"], callback_data=f"fsnav:ep:{tok}:{section['key']}:{epage}:{it['g_idx']}", style="primary"))
        if len(cur_row) == 5:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    if total_pages > 1:
        nav_row = []
        if epage > 0:
            nav_row.append(build_button("⬅️ Prev", callback_data=f"fsnav:sec:{tok}:{section['key']}:{epage - 1}", style="primary"))
        nav_row.append(build_button(f"📄 {epage + 1}/{total_pages}", callback_data="fsnav:noop", style="primary"))
        if epage < total_pages - 1:
            nav_row.append(build_button("Next ➡️", callback_data=f"fsnav:sec:{tok}:{section['key']}:{epage + 1}", style="primary"))
        rows.append(nav_row)

    if quals:
        q_row: list[InlineKeyboardButton] = []
        for q_idx, q_name in enumerate(quals[:6]):
            q_row.append(build_button(f"⚡ All {q_name[:18]}", callback_data=f"fsnav:bulkq:{tok}:{section['key']}:{q_idx}", style="success"))
            if len(q_row) == 3:
                rows.append(q_row)
                q_row = []
        if q_row:
            rows.append(q_row)

    if has_multi_sec:
        rows.append([build_button("⬅️ Back to Seasons", callback_data=f"fsnav:slist:{tok}:0", style="primary")])

    text = (
        f"🎬 <b>{html.escape(title or 'Files')}</b>\n"
        f"📺 <b>{html.escape(section['short'])}</b> ({len(items)} available)\n\n"
        "🔘 <b>Select an episode:</b>"
    )
    return text, _kb(rows)


def _fs_build_switch_kb(
    tok: str,
    title: str,
    group: dict,
    g_idx: int,
    skey: str | None = None,
    epage: int = 0,
    has_seasons: bool = True,
) -> tuple[str, InlineKeyboardMarkup]:
    btns = group.get("buttons") or []
    rows: list[list[InlineKeyboardButton]] = []
    cur_row: list[InlineKeyboardButton] = []
    for b_idx, b in enumerate(btns):
        lbl = str(b.get("name") or f"File {b_idx + 1}").strip()[:28]
        cur_row.append(build_button(f"⚡ {lbl}", callback_data=f"fsnav:send:{tok}:{g_idx}:{b_idx}", style="success"))
        if len(cur_row) == 3:
            rows.append(cur_row)
            cur_row = []
    if cur_row:
        rows.append(cur_row)

    back_row: list[InlineKeyboardButton] = []
    if skey is not None:
        back_row.append(build_button("⬅️ Back", callback_data=f"fsnav:sec:{tok}:{skey}:{epage}", style="primary"))
    if has_seasons:
        back_row.append(build_button("🏠 Seasons", callback_data=f"fsnav:slist:{tok}:0", style="primary"))
    if back_row:
        rows.append(back_row)

    g_name = str(group.get("name") or f"Group {g_idx + 1}")
    text = (
        f"🎬 <b>{html.escape(title or 'Files')}</b>\n"
        f"📁 <b>{html.escape(g_name)}</b>\n\n"
        "🎛️ <b>Select quality / switch to receive file:</b>"
    )
    return text, _kb(rows)



async def _fs_resolve_bundle_data(tok: str) -> tuple[dict | None, str, list[dict]]:
    """Load bundle and dynamically pull ALL available groups from catalog_pages when slug exists."""
    doc = await db.filestore_bundles.find_one({"_id": f"grp:{tok}"}) or await db.filestore_bundles.find_one({"_id": tok})
    if not doc:
        return None, "Files", []
    slug = str(doc.get("slug") or "").strip()
    title = str(doc.get("title") or slug or "Files")
    groups = [g for g in (doc.get("groups") or []) if isinstance(g, dict) and g.get("buttons")]
    if slug:
        try:
            page = await db.catalog_pages.find_one({"slug": slug}, {"_id": 0, "title": 1, "groups": 1})
            if page:
                title = str(page.get("title") or title)
                live_groups: list[dict] = []
                for g_idx, g in enumerate(page.get("groups") or [], start=1):
                    if not isinstance(g, dict):
                        continue
                    g_name = str(g.get("name") or f"Group {g_idx}").strip()
                    g_btns: list[dict] = []
                    for b in (g.get("buttons") or []):
                        if not isinstance(b, dict):
                            continue
                        raw_u = str(b.get("url") or b.get("link") or "").strip()
                        sc = str(b.get("code") or "").strip() or extract_any_playable_short_code(raw_u)
                        if not sc and raw_u:
                            from urllib.parse import urlparse as _up, parse_qs as _pq
                            ext_u = ""
                            if "/watch/ext" in raw_u or "/watch?" in raw_u:
                                try:
                                    cand = str((_pq(_up(raw_u).query).get("url") or [""])[0]).strip()
                                    if cand.startswith(("http://", "https://")):
                                        ext_u = cand
                                except Exception:
                                    pass
                            elif raw_u.startswith(("http://", "https://")) and not any(d in raw_u.lower() for d in ("t.me/", "telegram.me/", "telegram.dog/")):
                                ext_u = raw_u
                            if ext_u:
                                import hashlib as _hl
                                sc = "ext_" + _hl.sha1(ext_u.encode("utf-8")).hexdigest()[:12]
                        if sc:
                            g_btns.append({
                                "name": str(b.get("name") or b.get("text") or "Download").strip() or "Download",
                                "code": sc,
                            })
                    if g_btns:
                        live_groups.append({"name": g_name, "buttons": g_btns})
                if live_groups:
                    scope = str(doc.get("scope") or "all").lower()
                    target_s = doc.get("season")
                    if scope == "season" and target_s is not None:
                        filtered = []
                        for lg in live_groups:
                            nm = lg.get("name") or ""
                            matched_s = None
                            for pat in _FS_SEASON_EP_RE:
                                m = pat.search(nm)
                                if m:
                                    matched_s = int(m.group(1))
                                    break
                            if matched_s is None and _FS_EP_ONLY_RE.search(nm):
                                matched_s = 1
                            if matched_s == int(target_s):
                                filtered.append(lg)
                        groups = filtered or live_groups
                    elif scope == "extra":
                        filtered = []
                        for lg in live_groups:
                            nm = lg.get("name") or ""
                            is_ep = any(pat.search(nm) for pat in _FS_SEASON_EP_RE) or bool(_FS_EP_ONLY_RE.search(nm))
                            if not is_ep:
                                filtered.append(lg)
                        groups = filtered or live_groups
                    else:
                        groups = live_groups
        except Exception:
            pass
    return doc, title, groups


async def _fs_show_bundle_entry(client, user_id: int, bundle_token: str, reply_to_message: Message | None = None) -> tuple[int, str | None]:
    tok = (bundle_token or "").strip()
    doc, title, groups = await _fs_resolve_bundle_data(tok)
    if not doc:
        return -1, "Bundle not found or expired."

    if not groups:
        # Legacy flat-codes fallback
        return await deliver_filestore_bundle(client, user_id, tok, reply_to_message=reply_to_message)

    if len(groups) == 1:
        if len(groups[0]["buttons"]) == 1:
            sc = groups[0]["buttons"][0].get("code")
            fdata = await _fs_get_file_cached(str(sc)) if sc else None
            if not fdata:
                return 0, "File missing from database."
            await deliver_filestore_file(client, user_id, fdata, reply_to_message=reply_to_message)
            await _send_autodelete_notice(client, user_id, reply_to_message=reply_to_message)
            return 1, None
        text, kb = _fs_build_switch_kb(tok, title, groups[0], 0, skey=None, has_seasons=False)
        if reply_to_message:
            await reply_to_message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        else:
            await client.send_message(user_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return 1, None

    preset_q = str(doc.get("quality") or "").strip().lower()
    if preset_q:
        matched_codes = []
        for g in groups:
            for b in (g.get("buttons") or []):
                if str(b.get("name") or "").strip().lower() == preset_q and b.get("code"):
                    matched_codes.append(str(b["code"]))
                    break
        if matched_codes:
            sent_cnt = 0
            ordered_files = await _fs_batch_get_files_ordered(matched_codes)
            for fdata in ordered_files:
                await deliver_filestore_file(client, user_id, fdata, reply_to_message=reply_to_message)
                sent_cnt += 1
            if sent_cnt > 0:
                await _send_autodelete_notice(client, user_id, reply_to_message=reply_to_message)
                return sent_cnt, None

    sections = _fs_parse_bundle_sections(groups)
    if len(sections) == 1:
        text, kb = _fs_build_episodes_kb(tok, title, sections[0], epage=0, has_multi_sec=False, groups=groups)
    else:
        text, kb = _fs_build_seasons_kb(tok, title, sections, spage=0)
    if reply_to_message:
        await reply_to_message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await client.send_message(user_id, text, reply_markup=kb, parse_mode=ParseMode.HTML)
    return 1, None


async def _handle_fsnav_callback(client, callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user or user.is_bot:
        return
    uid = user.id
    parts = (callback.data or "").split(":")
    if len(parts) < 2:
        return await callback.answer()
    action = parts[1]
    if action == "noop":
        return await callback.answer()

    tok = parts[2] if len(parts) > 2 else ""
    doc, title, groups = await _fs_resolve_bundle_data(tok)
    if not doc:
        return await callback.answer("❌ Bundle expired or not found.", show_alert=True)
    sections = _fs_parse_bundle_sections(groups)

    if action == "slist":
        spage = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, kb = _fs_build_seasons_kb(tok, title, sections, spage=spage)
        await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return await callback.answer()

    if action == "sec":
        skey = parts[3] if len(parts) > 3 else ""
        epage = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        sec = next((s for s in sections if s["key"] == skey), sections[0] if sections else None)
        if not sec:
            return await callback.answer("Section not found.", show_alert=True)
        text, kb = _fs_build_episodes_kb(tok, title, sec, epage=epage, has_multi_sec=len(sections) > 1, groups=groups)
        await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return await callback.answer()

    if action == "ep":
        skey = parts[3] if len(parts) > 3 else ""
        epage = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        g_idx = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 0
        if g_idx < 0 or g_idx >= len(groups):
            return await callback.answer("Episode not found.", show_alert=True)
        text, kb = _fs_build_switch_kb(
            tok, title, groups[g_idx], g_idx, skey=skey, epage=epage, has_seasons=len(sections) > 1
        )
        await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return await callback.answer()

    if action == "bulkq":
        skey = parts[3] if len(parts) > 3 else ""
        q_idx = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        sec = next((s for s in sections if s["key"] == skey), None)
        items = sec["items"] if sec else [{"g_idx": i} for i in range(len(groups))]
        quals = _fs_extract_section_qualities(groups, items)
        if q_idx < 0 or q_idx >= len(quals):
            return await callback.answer("Quality option not found.", show_alert=True)
        q_target = quals[q_idx].lower()
        codes_to_send = []
        for it in items:
            gi = it["g_idx"]
            if 0 <= gi < len(groups):
                for b in (groups[gi].get("buttons") or []):
                    if str(b.get("name") or "").strip().lower() == q_target and b.get("code"):
                        codes_to_send.append(str(b["code"]))
                        break
        if not codes_to_send:
            return await callback.answer("No files matched that quality.", show_alert=True)
        await callback.answer(f"📤 Sending {len(codes_to_send)} {quals[q_idx]} {'file' if len(codes_to_send) == 1 else 'files'}…")
        sent_cnt = 0
        ordered_files = await _fs_batch_get_files_ordered(codes_to_send)
        for fdata in ordered_files:
            try:
                await deliver_filestore_file(client, uid, fdata)
                sent_cnt += 1
            except Exception as exc:
                logger.warning("bulkq delivery failed for %s: %s", fdata.get("short_code"), exc)
        if sent_cnt > 0:
            await _send_autodelete_notice(client, uid)
            await record_filestore_user(user, delivered=True)
        return

    if action == "send":
        g_idx = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        b_idx = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0
        if g_idx < 0 or g_idx >= len(groups):
            return await callback.answer("Episode not found.", show_alert=True)
        btns = groups[g_idx].get("buttons") or []
        if b_idx < 0 or b_idx >= len(btns):
            return await callback.answer("Quality option not found.", show_alert=True)
        code = str(btns[b_idx].get("code") or "")
        if _is_duplicate_fs_delivery(uid, f"nav_{code}", ttl=2.0):
            return await callback.answer("Already sending…")
        fdata = await _fs_get_file_cached(code)
        if not fdata:
            return await callback.answer("❌ File missing from database.", show_alert=True)
        await callback.answer("📤 Sending file…")
        try:
            await deliver_filestore_file(client, uid, fdata)
            await _send_autodelete_notice(client, uid)
            await record_filestore_user(user, delivered=True)
        except Exception as exc:
            await callback.message.reply(f"❌ <b>Could not deliver file:</b> <code>{html.escape(str(exc)[:200])}</code>", parse_mode=ParseMode.HTML)


async def stop_filestore_client():
    """Stop the secondary FileStore bot client if running."""
    global _filestore_client, _filestore_client_token
    client = _filestore_client
    _filestore_client = None
    _filestore_client_token = None
    if client is None:
        return
    try:
        if getattr(client, "is_connected", False):
            await client.stop()
    except Exception as e:
        logger.warning("Error stopping filestore client: %s", e)



_filestore_start_lock = asyncio.Lock()
_fs_inflight_msgs: dict[tuple[int, int, int], float] = {}
_fs_inflight_deliveries: dict[tuple[int, str], float] = {}
_batch_cache_index_ready = False


def _is_duplicate_fs_event(bot_obj, uid: int, msg_id: int, ttl: float = 15.0) -> bool:
    import time as _t
    now = _t.monotonic()
    for k, exp in list(_fs_inflight_msgs.items()):
        if exp < now:
            _fs_inflight_msgs.pop(k, None)
    key = (id(bot_obj), int(uid), int(msg_id))
    if key in _fs_inflight_msgs:
        return True
    _fs_inflight_msgs[key] = now + ttl
    return False


def _is_duplicate_fs_delivery(uid: int, code: str, ttl: float = 4.0) -> bool:
    import time as _t
    now = _t.monotonic()
    for k, exp in list(_fs_inflight_deliveries.items()):
        if exp < now:
            _fs_inflight_deliveries.pop(k, None)
    key = (int(uid), str(code))
    if key in _fs_inflight_deliveries:
        return True
    _fs_inflight_deliveries[key] = now + ttl
    return False


async def record_filestore_user(user, *, delivered: bool = False) -> None:
    if not user or getattr(user, "is_bot", False):
        return
    try:
        now = datetime.datetime.utcnow()
        update_doc: dict = {
            "$set": {
                "username": getattr(user, "username", None) or "",
                "first_name": getattr(user, "first_name", None) or "",
                "last_seen": now,
            },
            "$setOnInsert": {"first_seen": now},
        }
        if delivered:
            update_doc["$inc"] = {"deliveries": 1}
        await db.filestore_users.update_one({"user_id": int(user.id)}, update_doc, upsert=True)
    except Exception as e:
        logger.debug("record_filestore_user failed: %s", e)


async def build_filestore_stats_text(fallback_username: str = "") -> str:
    now = datetime.datetime.utcnow()
    day_ago = now - datetime.timedelta(hours=24)
    week_ago = now - datetime.timedelta(days=7)
    total_users = await db.filestore_users.count_documents({})
    active_24h = await db.filestore_users.count_documents({"last_seen": {"$gte": day_ago}})
    active_7d = await db.filestore_users.count_documents({"last_seen": {"$gte": week_ago}})
    agg = await db.filestore_users.aggregate([
        {"$group": {"_id": None, "total_del": {"$sum": {"$ifNull": ["$deliveries", 0]}}}}
    ]).to_list(1)
    total_deliveries = int(agg[0]["total_del"]) if agg else 0
    total_files = await files_col.count_documents({})
    cached_msgs = await db.batch_msg_cache.count_documents({})
    runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
    fs_user = (runtime.get("filestore_bot_username") or fallback_username or "").strip().lstrip("@")
    fsubs = await get_runtime_fsub_ids()
    adel = await get_filestore_auto_delete_seconds()
    adel_txt = "Off" if adel <= 0 else (f"{adel // 60} min" if adel % 60 == 0 else f"{adel} sec")
    active_base = (await get_watch_page_base_url()) or (await get_active_cloudflare_url()) or settings.BASE_URL or "Not set"
    return (
        "📊 <b>FileStore &amp; Bot Statistics</b>\n\n"
        f"👥 <b>Total FileStore Users:</b> <code>{total_users}</code>\n"
        f"🟢 <b>Active (24h):</b> <code>{active_24h}</code> · <b>(7d):</b> <code>{active_7d}</code>\n"
        f"📦 <b>Total Deliveries:</b> <code>{total_deliveries}</code>\n"
        f"🗂 <b>Indexed Files:</b> <code>{total_files}</code>\n"
        f"⚡ <b>Batch Cached Messages:</b> <code>{cached_msgs}</code>\n\n"
        f"🤖 <b>FileStore Bot:</b> <code>@{html.escape(fs_user or 'primary')}</code>\n"
        f"📢 <b>FSub Channels:</b> <code>{len(fsubs)}</code>\n"
        f"⏱ <b>Auto-Delete:</b> <code>{adel_txt}</code>\n"
        f"🌐 <b>Base URL:</b> <code>{html.escape(str(active_base))}</code>"
    )


async def handle_genlink_command(client, message: Message, fallback_username: str = ""):
    user = message.from_user
    if not user or user.is_bot:
        return
    await refresh_runtime_admin_cache()
    if not _is_admin_user(user.id):
        return await message.reply("🚫 Admins only.")

    def _has_any_media(m: Message | None) -> bool:
        if not m:
            return False
        return bool(m.document or m.video or m.animation or m.audio or m.voice or m.video_note or m.photo)

    def _parse_tg_msg_link(raw_text: str):
        m = re.search(
            r"https?://(?:t\.me|telegram\.me|telegram\.dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]{4,})/(?:\d+/)?(\d+))",
            raw_text or "",
        )
        if not m:
            return None, None
        if m.group(1):
            return int("-100" + m.group(1)), int(m.group(2))
        return "@" + m.group(3), int(m.group(4))

    cmd_raw = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
    link_chat_ref, link_msg_id = _parse_tg_msg_link(cmd_raw)
    from_msg_link = False
    target = None
    fetch_client = client

    if link_chat_ref is not None and link_msg_id is not None:
        from_msg_link = True
        try:
            target = await client.get_messages(link_chat_ref, link_msg_id)
            if isinstance(target, list):
                target = target[0] if target else None
        except Exception as e_first:
            logger.debug("genlink get_messages failed on active client: %s", e_first)
            target = None
        if not target or getattr(target, "empty", False):
            fallback_clients = []
            primary_bot = getattr(session_manager, "bot_client", None)
            if primary_bot and primary_bot is not client:
                fallback_clients.append(primary_bot)
            fs_cli = globals().get("_filestore_client")
            if fs_cli and fs_cli is not client and fs_cli is not primary_bot:
                fallback_clients.append(fs_cli)
            for fc in fallback_clients:
                try:
                    cand = await fc.get_messages(link_chat_ref, link_msg_id)
                    if isinstance(cand, list):
                        cand = cand[0] if cand else None
                    if cand and not getattr(cand, "empty", False):
                        target = cand
                        fetch_client = fc
                        break
                except Exception as e_fc:
                    logger.debug("genlink fallback get_messages failed: %s", e_fc)
        if not target or getattr(target, "empty", False):
            return await message.reply(
                "❌ <b>Could not fetch that message link.</b>\n\n"
                "> Make sure the bot is a <b>member/admin</b> in that channel/group and the message still exists.",
                parse_mode=ParseMode.HTML,
            )
    else:
        target = message.reply_to_message
        if not target:
            if _has_any_media(message):
                target = message
            else:
                return await message.reply(
                    "🔗 <b>Generate Deep Link (<code>/genlink</code>)</b>\n\n"
                    "> • Reply to <b>any file, video, photo, audio, or text message</b> with <code>/genlink</code>\n"
                    "> • Or send <code>/genlink https://t.me/c/1234567890/123</code> (or public <code>t.me/channel/123</code>)\n"
                    "> The bot will deliver the message content (with Watch &amp; Download URLs for media) and styled buttons.",
                    parse_mode=ParseMode.HTML,
                )

    chat_id = target.chat.id if target.chat else message.chat.id
    msg_id = target.id
    existing = await files_col.find_one({"chat_id": chat_id, "message_id": msg_id})

    if _has_any_media(target):
        media = target.document or target.video or target.audio or target.animation or target.photo or target.voice or target.video_note
        if target.document:
            file_name = media.file_name or "file"
            mime_type = media.mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream"
            file_size = getattr(media, "file_size", None) or 0
        elif target.video:
            file_name = getattr(media, "file_name", None) or f"video_{media.file_unique_id}.mp4"
            mime_type = media.mime_type or "video/mp4"
            file_size = getattr(media, "file_size", None) or 0
        elif target.audio:
            file_name = media.file_name or f"audio_{media.file_unique_id}.mp3"
            mime_type = media.mime_type or "audio/mpeg"
            file_size = getattr(media, "file_size", None) or 0
        elif target.animation:
            file_name = getattr(media, "file_name", None) or f"animation_{media.file_unique_id}.mp4"
            mime_type = media.mime_type or "video/mp4"
            file_size = getattr(media, "file_size", None) or 0
        elif target.photo:
            media = target.photo[-1] if isinstance(target.photo, (list, tuple)) else target.photo
            file_name, mime_type = f"photo_{media.file_unique_id}.jpg", "image/jpeg"
            file_size = getattr(media, "file_size", None) or 0
        elif target.voice:
            file_name, mime_type = f"voice_{media.file_unique_id}.ogg", media.mime_type or "audio/ogg"
            file_size = getattr(media, "file_size", None) or 0
        else:
            file_name, mime_type = f"video_note_{media.file_unique_id}.mp4", "video/mp4"
            file_size = getattr(media, "file_size", None) or 0
        caption = getattr(target, "caption", None) or ""
        file_name = extract_filename_from_caption(caption, file_name)
        file_id = str(getattr(media, "file_id", "") or "")
        file_unique_id = str(getattr(media, "file_unique_id", "") or msg_id)
        content_type = "media"
        text_content = caption
    else:
        raw_txt = (getattr(target, "text", None) or getattr(target, "caption", None) or "").strip()
        if not raw_txt:
            return await message.reply("❌ Replied message has no media or text content.")
        file_name = f"Message #{msg_id}"
        mime_type = "text/plain"
        file_size = len(raw_txt.encode("utf-8"))
        file_id = ""
        file_unique_id = f"text_{chat_id}_{msg_id}"
        content_type = "text"
        text_content = raw_txt

    # Ensure the FileStore bot can deliver the message when users open the deep link:
    # if it cannot directly access a private source channel from /genlink, mirror a copy to CHANNEL_ID.
    storage_chat_id = None
    storage_message_id = None
    fs_access_warning = False
    if from_msg_link and content_type == "media":
        fs_cli = globals().get("_filestore_client")
        fs_can_read = (fs_cli is None) or (fs_cli is fetch_client)
        if fs_cli is not None and fs_cli is not fetch_client:
            try:
                chk = await fs_cli.get_messages(chat_id, msg_id)
                if isinstance(chk, list):
                    chk = chk[0] if chk else None
                fs_can_read = bool(chk and not getattr(chk, "empty", False))
            except Exception:
                fs_can_read = False
        if not fs_can_read:
            if settings.CHANNEL_ID and int(settings.CHANNEL_ID) != int(chat_id):
                try:
                    mirrored = await fetch_client.copy_message(
                        chat_id=int(settings.CHANNEL_ID),
                        from_chat_id=chat_id,
                        message_id=msg_id,
                    )
                    if mirrored and getattr(mirrored, "id", None):
                        storage_chat_id = int(settings.CHANNEL_ID)
                        storage_message_id = int(mirrored.id)
                except Exception as _me:
                    logger.debug("genlink mirror to CHANNEL_ID failed: %s", _me)
                    fs_access_warning = True
            else:
                fs_access_warning = True

    if existing and existing.get("short_code"):
        short_code = existing["short_code"]
        update_fields = {
            "content_type": content_type,
            "text_content": text_content,
            "filename": file_name,
            "mime_type": mime_type,
            "file_size": file_size,
            "file_id": file_id or existing.get("file_id", ""),
            "file_unique_id": file_unique_id or existing.get("file_unique_id", ""),
            "chat_id": chat_id,
            "message_id": msg_id,
        }
        if storage_chat_id is not None and storage_message_id is not None:
            update_fields["storage_chat_id"] = storage_chat_id
            update_fields["storage_message_id"] = storage_message_id
        try:
            await files_col.update_one({"short_code": short_code}, {"$set": update_fields})
        except Exception as _ue:
            logger.debug("genlink existing update skipped: %s", _ue)
    else:
        short_code = generate_short_code()
        doc = FileMetadata(
            file_id=file_id,
            file_unique_id=file_unique_id,
            filename=file_name,
            mime_type=mime_type,
            file_size=file_size,
            uploader_id=user.id,
            short_code=short_code,
            chat_id=chat_id,
            message_id=msg_id,
            expiry_time=None,
        ).dict()
        doc["content_type"] = content_type
        doc["text_content"] = text_content
        if storage_chat_id is not None and storage_message_id is not None:
            doc["storage_chat_id"] = storage_chat_id
            doc["storage_message_id"] = storage_message_id
        await files_col.insert_one(doc)
    # Invalidate in-memory FileStore cache so the deep link immediately serves the updated content.
    try:
        if "_fs_file_cache" in globals() and isinstance(_fs_file_cache, dict):
            _fs_file_cache.pop(short_code, None)
    except Exception:
        pass

    runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
    fs_user = (runtime.get("filestore_bot_username") or fallback_username or "").strip().lstrip("@")
    if not fs_user:
        try:
            me = await client.get_me()
            fs_user = (getattr(me, "username", None) or "").strip().lstrip("@")
        except Exception:
            fs_user = ""
    base_url = (
        (await get_watch_page_base_url())
        or (await get_active_cloudflare_url())
        or settings.BASE_URL
        or ""
    ).rstrip("/")
    deep_link = filestore_deep_link(fs_user, short_code) if fs_user else f"/start file_{short_code}"
    watch_url = f"{base_url}/watch/{short_code}" if (content_type == "media" and base_url and runtime.get("streaming_enabled", True)) else ""
    dl_url = f"{base_url}/dl/{short_code}" if (content_type == "media" and base_url and runtime.get("downloads_enabled", True)) else ""

    lines = [
        "✅ <b>Deep Link Generated!</b>\n",
        f"📁 <b>Item:</b> <code>{html.escape(str(file_name))}</code>",
        f"🔗 <b>FileStore Link:</b> <code>{html.escape(deep_link)}</code>",
    ]
    if watch_url:
        lines.append(f"▶️ <b>Watch:</b> <code>{html.escape(watch_url)}</code>")
    if dl_url:
        lines.append(f"⬇️ <b>Download:</b> <code>{html.escape(dl_url)}</code>")
    if fs_access_warning:
        lines.append("\n⚠️ <i>Note: Add your FileStore bot to that source channel so users can receive this media via the deep link.</i>")

    btn_rows = []
    media_row = []
    if watch_url:
        media_row.append(build_button("🍿 Watch Online", url=watch_url, style="primary"))
    if dl_url:
        media_row.append(build_button("⬇️ Download", url=dl_url, style="success"))
    if media_row:
        btn_rows.append(media_row)
    if fs_user:
        btn_rows.append([build_button("📥 Open Deep Link", url=deep_link, style="primary")])
    kb = _kb(btn_rows) if btn_rows else None

    summary_html = "\n".join(lines)
    if from_msg_link and content_type == "media":
        cap_out = summary_html
        if len(cap_out) > 1000:
            cap_out = cap_out[:997] + "..."
        delivered_media = False
        try:
            await client.copy_message(
                chat_id=message.chat.id,
                from_chat_id=chat_id,
                message_id=msg_id,
                caption=cap_out,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
                reply_to_message_id=message.id,
            )
            delivered_media = True
        except Exception as e_copy:
            if fetch_client is not client:
                try:
                    await fetch_client.copy_message(
                        chat_id=message.chat.id,
                        from_chat_id=chat_id,
                        message_id=msg_id,
                        caption=cap_out,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                    )
                    delivered_media = True
                except Exception:
                    pass
            if not delivered_media:
                logger.debug("genlink copy_message fallback to text: %s", e_copy)
        if not delivered_media:
            await message.reply(summary_html, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
    else:
        if from_msg_link and content_type == "text" and text_content:
            snippet = html.escape(text_content[:1800])
            summary_html = f"{summary_html}\n\n<blockquote>{snippet}</blockquote>"
        await message.reply(summary_html, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)





async def handle_filestore_batch_command(client, message: Message, fallback_username: str = ""):
    """Generate a single FileStore batch deep link (?start=batch_<token>) from a Telegram message range."""
    user = message.from_user
    if not user or user.is_bot:
        return
    await refresh_runtime_admin_cache()
    if not _is_admin_user(user.id):
        return await message.reply("🚫 Admins only.")

    raw_text = (getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
    range_re = re.compile(
        r"https?://(?:t\.me|telegram\.me|telegram\.dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]{4,})/(?:\d+/)?(\d+))"
        r"(?:\s*[-–]\s*(?:https?://(?:t\.me|telegram\.me|telegram\.dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]{4,})/(?:\d+/)?(\d+))|(\d+)))?"
    )
    chat_ref = None
    start_id = None
    end_id = None

    m_range = range_re.search(raw_text)
    if m_range and (m_range.group(6) or m_range.group(8) or m_range.group(9)):
        if m_range.group(1):
            chat_ref = int("-100" + m_range.group(1))
            start_id = int(m_range.group(2))
        else:
            chat_ref = "@" + m_range.group(3)
            start_id = int(m_range.group(4))
        if m_range.group(6):
            if int("-100" + m_range.group(5)) != chat_ref:
                return await message.reply("❌ Start and end links must be in the same channel.")
            end_id = int(m_range.group(6))
        elif m_range.group(8):
            if ("@" + m_range.group(7)).lower() != str(chat_ref).lower():
                return await message.reply("❌ Start and end links must be in the same channel.")
            end_id = int(m_range.group(8))
        else:
            end_id = int(m_range.group(9))
    else:
        all_links = list(re.finditer(
            r"https?://(?:t\.me|telegram\.me|telegram\.dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]{4,})/(?:\d+/)?(\d+))",
            raw_text,
        ))
        if len(all_links) >= 2:
            def _p(m):
                if m.group(1):
                    return int("-100" + m.group(1)), int(m.group(2))
                return "@" + m.group(3), int(m.group(4))
            c1, id1 = _p(all_links[0])
            c2, id2 = _p(all_links[-1])
            if str(c1).lower() != str(c2).lower():
                return await message.reply("❌ Start and end links must be in the same channel.")
            chat_ref, start_id, end_id = c1, id1, id2
        elif len(all_links) == 1:
            m = all_links[0]
            if m.group(1):
                chat_ref = int("-100" + m.group(1))
                start_id = int(m.group(2))
            else:
                chat_ref = "@" + m.group(3)
                start_id = int(m.group(4))
            end_id = start_id

    if chat_ref is None or start_id is None or end_id is None:
        return await message.reply(
            "📦 <b>FileStore Batch Link (<code>/batch</code>)</b>\n\n"
            "> • <code>/batch https://t.me/c/1234567890/100-115</code>\n"
            "> • <code>/batch https://t.me/c/1234567890/100 https://t.me/c/1234567890/115</code>\n"
            "> • <code>/batch https://t.me/channel/100-115</code>\n\n"
            "When a user opens the generated batch link, all items in that range are delivered sequentially.",
            parse_mode=ParseMode.HTML,
        )

    if start_id > end_id:
        start_id, end_id = end_id, start_id
    total_requested = end_id - start_id + 1
    if total_requested > 200:
        return await message.reply(f"❌ Range too large ({total_requested} messages). Maximum is 200 per batch link.")

    status = await message.reply(f"⏳ Scanning <b>{total_requested}</b> message(s)…", parse_mode=ParseMode.HTML)

    def _has_any_media(m: Message | None) -> bool:
        if not m:
            return False
        return bool(m.document or m.video or m.animation or m.audio or m.voice or m.video_note or m.photo)

    fetch_client = client
    msg_ids = list(range(start_id, end_id + 1))
    fetched_msgs: list[Message] = []
    for i in range(0, len(msg_ids), 50):
        chunk = msg_ids[i:i + 50]
        try:
            res = await fetch_client.get_messages(chat_ref, chunk)
            if not isinstance(res, list):
                res = [res] if res else []
            if not any(m and not getattr(m, "empty", False) for m in res) and i == 0:
                primary_bot = getattr(session_manager, "bot_client", None)
                if primary_bot and primary_bot is not fetch_client:
                    res2 = await primary_bot.get_messages(chat_ref, chunk)
                    if not isinstance(res2, list):
                        res2 = [res2] if res2 else []
                    if any(m and not getattr(m, "empty", False) for m in res2):
                        fetch_client = primary_bot
                        res = res2
            fetched_msgs.extend(res)
        except Exception as _fe:
            if i == 0:
                primary_bot = getattr(session_manager, "bot_client", None)
                if primary_bot and primary_bot is not fetch_client:
                    try:
                        res2 = await primary_bot.get_messages(chat_ref, chunk)
                        if not isinstance(res2, list):
                            res2 = [res2] if res2 else []
                        fetch_client = primary_bot
                        fetched_msgs.extend(res2)
                        continue
                    except Exception:
                        pass
            logger.debug("fs /batch fetch chunk failed: %s", _fe)

    valid_msgs = [m for m in fetched_msgs if m and not getattr(m, "empty", False)]
    valid_msgs.sort(key=lambda m: int(getattr(m, "id", 0) or 0))
    if not valid_msgs:
        return await status.edit_text(
            "❌ <b>No accessible messages found in that range.</b>\n\n"
            "> Make sure the bot is a <b>member/admin</b> in that channel/group.",
            parse_mode=ParseMode.HTML,
        )

    codes: list[str] = []
    media_count = 0
    text_count = 0
    fs_cli = globals().get("_filestore_client")

    for target in valid_msgs:
        t_chat_id = target.chat.id if target.chat else chat_ref
        t_msg_id = int(target.id)
        if _has_any_media(target):
            media = target.document or target.video or target.audio or target.animation or target.photo or target.voice or target.video_note
            if target.document:
                file_name = media.file_name or "file"
                mime_type = media.mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream"
                file_size = getattr(media, "file_size", None) or 0
            elif target.video:
                file_name = getattr(media, "file_name", None) or f"video_{media.file_unique_id}.mp4"
                mime_type = media.mime_type or "video/mp4"
                file_size = getattr(media, "file_size", None) or 0
            elif target.audio:
                file_name = media.file_name or f"audio_{media.file_unique_id}.mp3"
                mime_type = media.mime_type or "audio/mpeg"
                file_size = getattr(media, "file_size", None) or 0
            elif target.animation:
                file_name = getattr(media, "file_name", None) or f"animation_{media.file_unique_id}.mp4"
                mime_type = media.mime_type or "video/mp4"
                file_size = getattr(media, "file_size", None) or 0
            elif target.photo:
                media = target.photo[-1] if isinstance(target.photo, (list, tuple)) else target.photo
                file_name, mime_type = f"photo_{media.file_unique_id}.jpg", "image/jpeg"
                file_size = getattr(media, "file_size", None) or 0
            elif target.voice:
                file_name, mime_type = f"voice_{media.file_unique_id}.ogg", media.mime_type or "audio/ogg"
                file_size = getattr(media, "file_size", None) or 0
            else:
                file_name, mime_type = f"video_note_{media.file_unique_id}.mp4", "video/mp4"
                file_size = getattr(media, "file_size", None) or 0
            caption = getattr(target, "caption", None) or ""
            file_name = extract_filename_from_caption(caption, file_name)
            file_id = str(getattr(media, "file_id", "") or "")
            file_unique_id = str(getattr(media, "file_unique_id", "") or t_msg_id)
            content_type = "media"
            text_content = caption
            media_count += 1
        else:
            raw_txt = (getattr(target, "text", None) or getattr(target, "caption", None) or "").strip()
            if not raw_txt:
                continue
            file_name = f"Message #{t_msg_id}"
            mime_type = "text/plain"
            file_size = len(raw_txt.encode("utf-8"))
            file_id = ""
            file_unique_id = f"text_{t_chat_id}_{t_msg_id}"
            content_type = "text"
            text_content = raw_txt
            text_count += 1

        storage_chat_id = None
        storage_message_id = None
        if content_type == "media" and fs_cli is not None and fs_cli is not fetch_client and settings.CHANNEL_ID:
            try:
                if int(settings.CHANNEL_ID) != int(t_chat_id):
                    mirrored = await fetch_client.copy_message(
                        chat_id=int(settings.CHANNEL_ID),
                        from_chat_id=t_chat_id,
                        message_id=t_msg_id,
                    )
                    if mirrored and getattr(mirrored, "id", None):
                        storage_chat_id = int(settings.CHANNEL_ID)
                        storage_message_id = int(mirrored.id)
            except Exception as _me:
                logger.debug("fs /batch mirror skipped for %s/%s: %s", t_chat_id, t_msg_id, _me)

        existing = await files_col.find_one({"chat_id": t_chat_id, "message_id": t_msg_id})
        if existing and existing.get("short_code"):
            sc = existing["short_code"]
            upd = {
                "content_type": content_type,
                "text_content": text_content,
                "filename": file_name,
                "mime_type": mime_type,
                "file_size": file_size,
                "file_id": file_id or existing.get("file_id", ""),
                "file_unique_id": file_unique_id or existing.get("file_unique_id", ""),
                "chat_id": t_chat_id,
                "message_id": t_msg_id,
            }
            if storage_chat_id is not None and storage_message_id is not None:
                upd["storage_chat_id"] = storage_chat_id
                upd["storage_message_id"] = storage_message_id
            await files_col.update_one({"short_code": sc}, {"$set": upd})
        else:
            sc = generate_short_code()
            doc = FileMetadata(
                file_id=file_id,
                file_unique_id=file_unique_id,
                filename=file_name,
                mime_type=mime_type,
                file_size=file_size,
                uploader_id=user.id,
                short_code=sc,
                chat_id=t_chat_id,
                message_id=t_msg_id,
                expiry_time=None,
            ).dict()
            doc["content_type"] = content_type
            doc["text_content"] = text_content
            if storage_chat_id is not None and storage_message_id is not None:
                doc["storage_chat_id"] = storage_chat_id
                doc["storage_message_id"] = storage_message_id
            await files_col.insert_one(doc)
        try:
            if "_fs_file_cache" in globals() and isinstance(_fs_file_cache, dict):
                _fs_file_cache.pop(sc, None)
        except Exception:
            pass
        codes.append(sc)

    if not codes:
        return await status.edit_text("❌ No media or text messages found in that range.")

    import secrets as _sec
    from datetime import datetime as _dt, timezone as _tz
    tok = _sec.token_urlsafe(8).replace("-", "").replace("_", "")[:12]
    await db.filestore_bundles.update_one(
        {"_id": f"grp:{tok}"},
        {"$set": {
            "codes": codes,
            "type": "fs_batch",
            "chat_id": chat_ref,
            "start_id": start_id,
            "end_id": end_id,
            "created_by": user.id,
            "created_at": _dt.now(_tz.utc),
        }},
        upsert=True,
    )

    runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
    fs_user = (runtime.get("filestore_bot_username") or fallback_username or "").strip().lstrip("@")
    if not fs_user:
        try:
            me = await client.get_me()
            fs_user = (getattr(me, "username", None) or "").strip().lstrip("@")
        except Exception:
            fs_user = ""
    batch_link = f"https://t.me/{fs_user}?start=batch_{tok}" if fs_user else f"/start batch_{tok}"
    kb = _kb([[build_button("📥 Open Batch Link", url=batch_link, style="primary")]]) if fs_user else None

    await status.edit_text(
        "✅ <b>Batch Link Generated!</b>\n\n"
        f"📦 <b>Items:</b> <code>{len(codes)}</code> ({media_count} media, {text_count} text)\n"
        f"🔢 <b>Range:</b> <code>{start_id}</code> – <code>{end_id}</code>\n"
        f"🔗 <b>Batch Link:</b> <code>{html.escape(batch_link)}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
        disable_web_page_preview=True,
    )


_miniapp_client = None
_miniapp_client_token: str | None = None
_miniapp_start_lock = asyncio.Lock()
_awaiting_miniapp: dict[int, str] = {}
_miniapp_pending_fsub: dict[int, dict] = {}
_miniapp_keepalive_task = None


async def _get_miniapp_website_url() -> str:
    admin_url = await get_admin_base_url()
    runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
    candidates = []
    if admin_url:
        candidates.append(str(admin_url))
    if runtime.get("admin_base_url"):
        candidates.append(str(runtime["admin_base_url"]))
    for u in (runtime.get("website_urls") or []):
        if u:
            candidates.append(str(u))
    if getattr(settings, "WEBSITE_URL", None):
        candidates.append(str(settings.WEBSITE_URL))
    if getattr(settings, "BASE_URL", None):
        candidates.append(str(settings.BASE_URL))
    if runtime.get("cloudflare_url"):
        candidates.append(str(runtime["cloudflare_url"]))

    def _is_ngrok(u: str) -> bool:
        low = u.lower()
        return "ngrok" in low

    https_clean = []
    https_ngrok = []
    http_fallback = []
    for raw in candidates:
        c = (raw or "").strip().rstrip("/")
        if not c:
            continue
        if c.startswith("https://"):
            if _is_ngrok(c):
                https_ngrok.append(c)
            else:
                https_clean.append(c)
        elif c.startswith("http://"):
            http_fallback.append(c)

    if https_clean:
        return https_clean[0]
    if https_ngrok:
        return https_ngrok[0]
    if http_fallback:
        return http_fallback[0]
    return ""

async def _set_miniapp_menu_button(token: str, site_url: str) -> None:
    if not token or not site_url or not site_url.startswith("https://"):
        return
    try:
        import httpx
        async with httpx.AsyncClient(timeout=8.0) as hc:
            await hc.post(
                f"https://api.telegram.org/bot{token}/setChatMenuButton",
                json={
                    "menu_button": {
                        "type": "web_app",
                        "text": "Open Website",
                        "web_app": {"url": site_url},
                    }
                },
            )
    except Exception as e:
        logger.debug("setChatMenuButton failed: %s", e)


async def _resolve_miniapp_target_path(payload: str) -> str:
    p = (payload or "").strip()
    if not p or p == "web":
        return ""
    if p.startswith("p_"):
        try:
            import base64
            b = p[2:]
            b += "=" * ((4 - len(b) % 4) % 4)
            decoded = base64.urlsafe_b64decode(b.encode("ascii")).decode("utf-8", errors="ignore")
            if decoded.startswith("/") and not decoded.startswith("//"):
                return decoded
        except Exception:
            return ""
    if p.startswith("sa_"):
        tok = p[3:].strip()
        if tok:
            try:
                hdoc = await db.miniapp_handoffs.find_one({"_id": tok})
                dp = str((hdoc or {}).get("path") or "")
                if dp.startswith("/") and not dp.startswith("//"):
                    return dp
            except Exception:
                pass
            try:
                rec = await db.access_keys.find_one({"token": tok})
                tgt = str((rec or {}).get("target") or "/")
                if not tgt.startswith("/") or tgt.startswith("//"):
                    tgt = "/"
                sep = "&" if "?" in tgt else "?"
                return f"{tgt}{sep}sa={tok}"
            except Exception:
                return f"/?sa={tok}"
            return f"/?sa={tok}"
    if p.startswith("h_"):
        code = p[2:].strip()
        if code:
            try:
                doc = await db.miniapp_handoffs.find_one({"_id": code})
                dp = str((doc or {}).get("path") or "")
                if dp.startswith("/") and not dp.startswith("//"):
                    return dp
            except Exception:
                pass
    return ""


async def _deliver_miniapp_open_button(target_client, user_id: int, payload: str = "", reply_target=None, is_edit: bool = False, verified_banner: bool = False):
    from cbgram.types import WebAppInfo
    site_url = await _get_miniapp_website_url()
    if not site_url or not site_url.startswith("https://"):
        msg = (
            "⚠️ <b>Website HTTPS URL is not configured yet.</b>\n\n"
            "Admin: set a public HTTPS URL with <code>/baseurl https://...</code> first."
        )
        if reply_target and is_edit:
            await reply_target.edit_text(msg, parse_mode=ParseMode.HTML)
        elif reply_target:
            await reply_target.reply(msg, parse_mode=ParseMode.HTML)
        else:
            await target_client.send_message(user_id, msg, parse_mode=ParseMode.HTML)
        return

    target_path = await _resolve_miniapp_target_path(payload)
    open_url = site_url.rstrip("/") + target_path if target_path else site_url
    kb = _kb([[build_button("🌐 Click to Open Website", web_app=WebAppInfo(url=open_url))]])
    header = "✅ <b>Joined &amp; Verified!</b>\n\n" if verified_banner else f"🎬 <b>{html.escape(settings.BRANDING)} Mini App</b>\n\n"
    txt = header + "Click the button below to open the website inside Telegram:"
    if reply_target and is_edit:
        await reply_target.edit_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif reply_target:
        await reply_target.reply(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
    else:
        await target_client.send_message(user_id, txt, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _ensure_miniapp_keepalive():
    """Gentle FloodWait-safe background FSub watcher (no unnecessary bot restarts)."""
    global _miniapp_keepalive_task
    if _miniapp_keepalive_task is not None and not _miniapp_keepalive_task.done():
        return

    async def _loop():
        import time as _t
        from cbgram.errors import FloodWait
        while True:
            try:
                await asyncio.sleep(12)
                if _miniapp_client is None or not _miniapp_pending_fsub:
                    continue
                now = _t.monotonic()
                for uid in [u for u, info in list(_miniapp_pending_fsub.items()) if now > info.get("expires", 0)]:
                    _miniapp_pending_fsub.pop(uid, None)
                if not _miniapp_pending_fsub:
                    continue
                runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
                fsub_list = runtime.get("miniapp_fsub") or runtime.get("runtime_fsub") or []
                if not fsub_list:
                    _miniapp_pending_fsub.clear()
                    continue
                from app.utils.fsub import check_custom_fsub_status
                for uid, info in list(_miniapp_pending_fsub.items())[:25]:
                    try:
                        ok, _, _ = await check_custom_fsub_status(_miniapp_client, uid, fsub_list)
                        if ok:
                            _miniapp_pending_fsub.pop(uid, None)
                            await _deliver_miniapp_open_button(
                                _miniapp_client, uid, payload=info.get("payload", ""), verified_banner=True
                            )
                        await asyncio.sleep(0.4)
                    except FloodWait as fw:
                        await asyncio.sleep(min(int(getattr(fw, "value", 5)) + 1, 60))
                        break
                    except Exception:
                        pass
            except asyncio.CancelledError:
                break
            except FloodWait as fw:
                await asyncio.sleep(min(int(getattr(fw, "value", 5)) + 1, 60))
            except Exception as exc:
                logger.debug("Mini App watcher error: %s", exc)

    _miniapp_keepalive_task = asyncio.create_task(_loop())


async def stop_miniapp_client() -> None:
    global _miniapp_client, _miniapp_client_token, _miniapp_keepalive_task
    if _miniapp_keepalive_task is not None and not _miniapp_keepalive_task.done():
        _miniapp_keepalive_task.cancel()
        _miniapp_keepalive_task = None
    _miniapp_pending_fsub.clear()
    if _miniapp_client is not None:
        try:
            await _miniapp_client.stop()
        except Exception:
            pass
        _miniapp_client = None
        _miniapp_client_token = None


async def start_miniapp_client(token: str, username: str | None = None) -> dict:
    """Start a dedicated 24/7 bot that strictly serves the Website as a Telegram Mini App with FSub."""
    global _miniapp_client, _miniapp_client_token
    async with _miniapp_start_lock:
        clean = (token or "").strip()
        if not clean or ":" not in clean:
            raise ValueError("Invalid bot token")
        if clean == (settings.BOT_TOKEN or "").strip():
            raise ValueError("Please use a dedicated bot token from @BotFather (different from the main bot).")

        if _miniapp_client is not None and _miniapp_client_token == clean:
            me = None
            try:
                me = await _miniapp_client.get_me()
            except Exception:
                pass
            await _ensure_miniapp_keepalive()
            return {
                "username": getattr(me, "username", None) or username or "",
                "already_running": True,
            }

        if _miniapp_client is not None:
            try:
                await _miniapp_client.stop()
            except Exception:
                pass
            _miniapp_client = None
            _miniapp_client_token = None

        client = Client(
            name=f"miniapp_{clean.split(':', 1)[0]}",
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            bot_token=clean,
            in_memory=True,
            workers=8,
            max_concurrent_transmissions=8,
        )

        async def _send_miniapp_access(target_client, user_id: int, reply_target, is_edit: bool = False, payload: str = ""):
            import time as _t
            runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
            fsub_list = runtime.get("miniapp_fsub") or runtime.get("runtime_fsub") or []
            cb_data = "miniapp:fsub:check"
            if fsub_list:
                from app.utils.fsub import check_custom_fsub_status
                ok, invite_rows, body = await check_custom_fsub_status(
                    target_client, user_id, fsub_list, callback_data=cb_data
                )
                if not ok:
                    _miniapp_pending_fsub[user_id] = {
                        "payload": payload,
                        "expires": _t.monotonic() + 900.0,
                    }
                    kb = _kb(invite_rows) if invite_rows else None
                    if is_edit:
                        await reply_target.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=kb)
                    else:
                        await reply_target.reply(body, parse_mode=ParseMode.HTML, reply_markup=kb)
                    return

            _miniapp_pending_fsub.pop(user_id, None)
            await _deliver_miniapp_open_button(
                target_client, user_id, payload=payload, reply_target=reply_target, is_edit=is_edit, verified_banner=is_edit
            )

        @client.on_message(filters.private)
        async def miniapp_private_handler(c, message: Message):
            try:
                user = message.from_user
                if not user or user.is_bot:
                    return
                payload = ""
                parts = (message.text or "").split(maxsplit=1)
                if len(parts) > 1 and parts[0].lower().startswith("/start"):
                    payload = parts[1].strip()
                await _send_miniapp_access(c, user.id, message, is_edit=False, payload=payload)
            except Exception as exc:
                logger.warning("miniapp_private_handler error: %s", exc)

        @client.on_callback_query(filters.regex(r"^miniapp:fsub:check(?::(.*))?$"))
        async def miniapp_fsub_check_cb(c, callback: CallbackQuery):
            try:
                user = callback.from_user
                if not user or user.is_bot:
                    return
                raw_match = (callback.matches[0].group(1) or "").strip() if getattr(callback, "matches", None) else ""
                pending_info = _miniapp_pending_fsub.get(user.id) or {}
                payload = raw_match or str(pending_info.get("payload") or "").strip()
                cb_data = "miniapp:fsub:check"
                runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
                fsub_list = runtime.get("miniapp_fsub") or runtime.get("runtime_fsub") or []
                if fsub_list:
                    from app.utils.fsub import check_custom_fsub_status
                    ok, invite_rows, body = await check_custom_fsub_status(
                        c, user.id, fsub_list, callback_data=cb_data
                    )
                    if not ok:
                        try:
                            _ma_alert = (
                                "⛔ You are banned from a required channel. Access is blocked."
                                if is_banned_fsub_result(body, invite_rows)
                                else "You still need to join all required channels/groups, then tap Try Again."
                            )
                            await callback.answer(_ma_alert, show_alert=True)
                        except Exception:
                            pass
                        try:
                            await callback.message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=_kb(invite_rows) if invite_rows else None)
                        except Exception:
                            pass
                        return
                _miniapp_pending_fsub.pop(user.id, None)
                try:
                    await callback.answer("✅ Verified!", show_alert=False)
                except Exception:
                    pass
                await _send_miniapp_access(c, user.id, callback.message, is_edit=True, payload=payload)
            except Exception as exc:
                logger.warning("miniapp_fsub_check_cb error: %s", exc)

        @client.on_chat_member_updated()
        async def miniapp_member_joined_event(c, update):
            try:
                u = getattr(update, "new_chat_member", None) and getattr(update.new_chat_member, "user", None)
                if not u or u.is_bot:
                    return
                uid = int(u.id)
                info = _miniapp_pending_fsub.get(uid)
                if not info:
                    return
                runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
                fsub_list = runtime.get("miniapp_fsub") or runtime.get("runtime_fsub") or []
                if fsub_list:
                    from app.utils.fsub import check_custom_fsub_status
                    ok, _, _ = await check_custom_fsub_status(c, uid, fsub_list)
                    if not ok:
                        return
                _miniapp_pending_fsub.pop(uid, None)
                await _deliver_miniapp_open_button(c, uid, payload=info.get("payload", ""), verified_banner=True)
            except Exception:
                pass

        install_bot_api_colored_buttons(client, clean)
        await client.start()
        me = await client.get_me()
        resolved_username = (getattr(me, "username", None) or username or "").strip().lstrip("@")
        try:
            await client.set_bot_commands([BotCommand("start", "Open Website Mini App")])
        except Exception:
            pass
        site_url = await _get_miniapp_website_url()
        await _set_miniapp_menu_button(clean, site_url)
        _miniapp_client = client
        _miniapp_client_token = clean
        await _ensure_miniapp_keepalive()
        logger.info("Mini App bot @%s started 24/7 (website=%s)", resolved_username, site_url)
        return {"username": resolved_username, "already_running": False}


async def start_filestore_client(token: str, username: str | None = None) -> dict:
    """
    Start a dedicated FileStore bot client with the given token so deep-link
    /start file_<code> is handled even when the FileStore bot is not the primary bot.
    Includes deduplication locks, FSub Try Again auto-delivery, /stats, /genlink, /help, /ping.
    """
    global _filestore_client, _filestore_client_token
    async with _filestore_start_lock:
        clean = (token or "").strip()
        if not clean or ":" not in clean:
            raise ValueError("Invalid bot token")

        if clean == (settings.BOT_TOKEN or "").strip():
            await stop_filestore_client()
            return {"same_as_primary": True, "username": username or ""}

        if _filestore_client is not None and _filestore_client_token == clean:
            me = None
            try:
                me = await _filestore_client.get_me()
            except Exception:
                pass
            return {
                "same_as_primary": False,
                "username": getattr(me, "username", None) or username or "",
                "already_running": True,
            }

        await stop_filestore_client()

        client = Client(
            name=f"filestore_{clean.split(':', 1)[0]}",
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            bot_token=clean,
            in_memory=True,
            workers=16,
            max_concurrent_transmissions=16,
        )

        @client.on_message(filters.command("start") & filters.private)
        async def filestore_start_handler(c, message: Message):
            user = message.from_user
            if not user or user.is_bot:
                return
            uid = user.id
            if _is_duplicate_fs_event(c, uid, message.id):
                return
            await record_filestore_user(user, delivered=False)

            payload = ""
            try:
                parts = (message.text or "").split(maxsplit=1)
                if len(parts) > 1:
                    payload = parts[1].strip()
            except Exception:
                payload = ""
            if not payload:
                await message.reply(
                    "📦 <b>FileStore Bot</b>\n\n"
                    "Open a file deep-link from the website to receive the file here.\n"
                    "Use /help to see available commands.",
                    parse_mode=ParseMode.HTML,
                )
                return
            if payload.lower().startswith(("grp_", "batch_")):
                gtok = payload.split("_", 1)[1].strip()
                if not gtok or _is_duplicate_fs_delivery(uid, "grp_" + gtok):
                    return
                ok, invite_rows, body = await check_fsub_status(c, uid, payload_code=f"grp_{gtok}")
                if not ok:
                    _msg_text = body if is_banned_fsub_result(body, invite_rows) else (body + "\n\n> Join all channels, then tap **🔄 Try Again** to get your files.")
                    await message.reply(
                        _msg_text,
                        reply_markup=_kb(invite_rows) if invite_rows else None,
                    )
                    return
                cnt, b_err = await _fs_show_bundle_entry(c, uid, gtok, message)
                if cnt > 0:
                    await record_filestore_user(user, delivered=True)
                elif cnt == -1:
                    await message.reply("❌ Files not found or bundle expired.")
                else:
                    await message.reply(f"❌ <b>Could not deliver files:</b> <code>{html.escape(str(b_err or 'Unknown error')[:200])}</code>", parse_mode=ParseMode.HTML)
                return
            code = payload[5:] if payload.lower().startswith("file_") else payload
            code = code.strip()
            if not code:
                return
            if _is_duplicate_fs_delivery(uid, code):
                return
            file_data = await _fs_get_file_cached(code)
            if not file_data:
                await message.reply("❌ File not found or link expired.")
                return
            ok, invite_rows, body = await check_fsub_status(c, uid, payload_code=code)
            if not ok:
                _msg_text = body if is_banned_fsub_result(body, invite_rows) else (body + "\n\n> Join all channels, then tap **🔄 Try Again** to get your file.")
                await message.reply(
                    _msg_text,
                    reply_markup=_kb(invite_rows) if invite_rows else None,
                )
                return
            try:
                await deliver_filestore_file(c, uid, file_data, message)
                await _send_autodelete_notice(c, uid, message)
                await record_filestore_user(user, delivered=True)
            except Exception as e:
                logger.exception("FileStore secondary delivery failed: %s", e)
                err = html.escape(str(e)[:220])
                await message.reply(
                    "❌ <b>Could not deliver this file</b>\n\n"
                    f"<code>{err}</code>\n\n"
                    "> Possible causes:\n"
                    "> • The bot cannot access the <b>source</b> channel/message (add the bot as a member/admin there)\n"
                    "> • The original message was deleted from Telegram\n"
                    "> • The file_id expired — re-run <code>/batch</code> or <code>/genlink</code> on the source",
                    parse_mode=ParseMode.HTML,
                )

        @client.on_callback_query(filters.regex(r"^fsnav:"))
        async def filestore_fsnav_cb(c, callback: CallbackQuery):
            await _handle_fsnav_callback(c, callback)

        @client.on_callback_query(filters.regex(r"^fsub:check(?::(.+))?$"))
        async def filestore_fsub_check(c, callback: CallbackQuery):
            user = callback.from_user
            if not user or user.is_bot:
                return
            uid = user.id
            code = (callback.matches[0].group(1) or "").strip() if getattr(callback, "matches", None) else ""
            ok, invite_rows, body = await check_fsub_status(c, uid, payload_code=code or None)
            if not ok:
                try:
                    _alert_txt = "⛔ You are banned from a required channel. Access is blocked." if is_banned_fsub_result(body, invite_rows) else "Please join all required channels first, then tap Try Again."
                    await callback.answer(_alert_txt, show_alert=True)
                except Exception:
                    pass
                try:
                    await callback.message.edit_text(body, reply_markup=_kb(invite_rows) if invite_rows else None)
                except Exception:
                    pass
                return
            try:
                await callback.answer("✅ Verified!", show_alert=False)
            except Exception:
                pass
            if code and code.startswith(("grp_", "batch_")) and not _is_duplicate_fs_delivery(uid, code):
                cnt, b_err = await _fs_show_bundle_entry(c, uid, code.split("_", 1)[1], callback.message)
                if cnt > 0:
                    await record_filestore_user(user, delivered=True)
                elif cnt == -1:
                    await callback.message.reply("❌ Files not found or bundle expired.")
                else:
                    await callback.message.reply(f"❌ <b>Could not deliver files:</b> <code>{html.escape(str(b_err or 'Unknown error')[:200])}</code>", parse_mode=ParseMode.HTML)
                return
            if code and not _is_duplicate_fs_delivery(uid, code):
                file_data = await _fs_get_file_cached(code)
                if file_data:
                    try:
                        await callback.message.edit_text("✅ **Verified!** Sending your file…")
                    except Exception:
                        pass
                    try:
                        await deliver_filestore_file(c, uid, file_data, callback.message)
                        await _send_autodelete_notice(c, uid, callback.message)
                        await record_filestore_user(user, delivered=True)
                        return
                    except Exception as e:
                        await callback.message.reply(f"❌ Delivery failed: `{e}`")
                        return
            try:
                await callback.message.edit_text("✅ **Access granted!** Open your link again.")
            except Exception:
                pass

        @client.on_message(filters.command("help") & filters.private)
        async def filestore_help(c, message: Message):
            user = message.from_user
            if not user or user.is_bot:
                return
            await refresh_runtime_admin_cache()
            is_adm = _is_admin_user(user.id)
            txt = (
                "📖 <b>FileStore Bot Help</b>\n\n"
                "• Click any <b>Get in Telegram</b> button on the website to receive files here.\n"
                "• <code>/ping</code> — Check bot response speed\n"
                "• <code>/about</code> — Bot information\n"
            )
            if is_adm:
                txt += (
                    "\n<b>Admin Commands:</b>\n"
                    "• <code>/genlink</code> — Reply or pass a message link to create a deep link\n"
                    "• <code>/batch</code> — Pass a message range link to create a batch deep link\n"
                    "• <code>/stats</code> — View FileStore users, deliveries &amp; cache stats\n"
                    "• <code>/fspanel</code> — View admins, FSub channels &amp; auto-delete settings"
                )
            await message.reply(txt, parse_mode=ParseMode.HTML)

        @client.on_message(filters.command("ping") & filters.private)
        async def filestore_ping(c, message: Message):
            import time as _t
            t0 = _t.monotonic()
            m = await message.reply("🏓 Pinging…")
            ms = int((_t.monotonic() - t0) * 1000)
            await m.edit_text(f"🏓 <b>Pong!</b> <code>{ms} ms</code>", parse_mode=ParseMode.HTML)

        @client.on_message(filters.command("about") & filters.private)
        async def filestore_about(c, message: Message):
            await message.reply(
                "🤖 <b>Dedicated FileStore Delivery Bot</b>\n\n"
                "> Fast, direct file &amp; message delivery with FSub and auto-delete support.",
                parse_mode=ParseMode.HTML,
            )

        @client.on_message(filters.command("stats") & filters.private)
        async def filestore_stats(c, message: Message):
            user = message.from_user
            if not user or user.is_bot:
                return
            await refresh_runtime_admin_cache()
            if not _is_admin_user(user.id):
                return await message.reply("🚫 Admins only.")
            txt = await build_filestore_stats_text(fallback_username=resolved_username)
            await message.reply(txt, parse_mode=ParseMode.HTML)

        @client.on_message(filters.command("genlink"))
        async def filestore_genlink(c, message: Message):
            await handle_genlink_command(c, message, fallback_username=resolved_username)

        @client.on_message(filters.command("batch"))
        async def filestore_batch(c, message: Message):
            await handle_filestore_batch_command(c, message, fallback_username=resolved_username)

        @client.on_message(filters.command("fspanel") & filters.private)
        async def secondary_fspanel(c, message: Message):
            user = message.from_user
            if not user or user.is_bot:
                return
            await refresh_runtime_admin_cache()
            if not _is_admin_user(user.id):
                return await message.reply("🚫 Admins only.")
            runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
            admins = await get_runtime_admins()
            fsubs = await get_runtime_fsub_ids()
            adel = await get_filestore_auto_delete_seconds()
            fs_user = (runtime.get("filestore_bot_username") or resolved_username or "").strip().lstrip("@")
            adel_txt = "off" if adel <= 0 else (f"{adel // 60} min" if adel % 60 == 0 else f"{adel} sec")
            await message.reply(
                "🛠 **FileStore Panel**\n\n"
                f"> Bot: `@{fs_user}`\n"
                f"> Auto-delete: `{adel_txt}`\n"
                f"> Admins: {', '.join('`'+str(a)+'`' for a in admins)}\n"
                f"> FSub IDs: {', '.join('`'+str(x)+'`' for x in fsubs) or '*(none)*'}\n\n"
                "Use primary bot `/fspanel` to edit settings, or `/stats` and `/genlink` right here."
            )

        install_bot_api_colored_buttons(client, clean)
        await client.start()
        try:
            me = await client.get_me()
            resolved_username = getattr(me, "username", None) or username or ""
        except Exception as e:
            try:
                await client.stop()
            except Exception:
                pass
            raise RuntimeError(f"FileStore bot getMe failed: {e}") from e

        try:
            await client.set_bot_commands([
                BotCommand("start", "Get file from deep link"),
                BotCommand("help", "Show help & commands"),
                BotCommand("genlink", "Message link or reply for deep link (admin)"),
                BotCommand("batch", "Generate batch deep link from range (admin)"),
            BotCommand("autoubdate", "Auto-post new/updated pages to channels (admin)"),
            BotCommand("languages", "Set languages for a catalog page (admin)"),
                BotCommand("stats", "FileStore users & stats (admin)"),
                BotCommand("fspanel", "Manage admins, fsub, auto-delete (admin)"),
                BotCommand("ping", "Check bot latency"),
            ])
        except Exception as e:
            logger.debug("Could not set FileStore bot commands: %s", e)

        _filestore_client = client
        _filestore_client_token = clean
        logger.info("FileStore secondary bot started as @%s", resolved_username)
        return {"same_as_primary": False, "username": resolved_username, "already_running": False}


async def resolve_bot_username_from_token(token: str) -> str:
    """Temporarily start a client to resolve public username from a bot token."""
    clean = (token or "").strip()
    if clean == (settings.BOT_TOKEN or "").strip():
        try:
            me = await session_manager.bot_client.get_me()
            return (getattr(me, "username", None) or "").strip()
        except Exception:
            return ""

    client = Client(
        name=f"HITLER YT_fs_resolve_{clean.split(':', 1)[0]}",
        api_id=settings.API_ID,
        api_hash=settings.API_HASH,
        bot_token=clean,
        in_memory=True,
        workers=4,
        no_updates=True,
    )
    await client.start()
    try:
        me = await client.get_me()
        return (getattr(me, "username", None) or "").strip()
    finally:
        try:
            await client.stop()
        except Exception:
            pass


def get_ist_greeting():
    ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now = datetime.datetime.now(ist_tz)
    hour = now.hour
    if 5 <= hour < 12:
        return "Good Morning 🌅"
    if 12 <= hour < 17:
        return "Good Afternoon ☀️"
    return "Good Evening 🌙"


def _kb(rows):
    colored_rows = []
    for row in (rows or []):
        c_row = []
        for b in row:
            if isinstance(b, InlineKeyboardButton) and not getattr(b, "_tg_style", None):
                c_row.append(build_button(
                    getattr(b, "text", "") or "",
                    url=getattr(b, "url", None),
                    callback_data=getattr(b, "callback_data", None),
                    web_app=getattr(b, "web_app", None),
                ))
            else:
                c_row.append(b)
        colored_rows.append(c_row)
    return _build_colored_markup(colored_rows)


# Cached runtime admin IDs (refreshed from Mongo on panel changes / startup)
_runtime_admin_cache: set[int] = set()


def _is_admin_user(user_id: int) -> bool:
    if user_id == settings.OWNER_ID or user_id in settings.admin_list:
        return True
    return int(user_id) in _runtime_admin_cache


async def refresh_runtime_admin_cache() -> None:
    global _runtime_admin_cache
    try:
        ids = await get_runtime_admins()
        _runtime_admin_cache = set(int(x) for x in ids)
    except Exception:
        pass


def extract_filename_from_caption(caption: str | None, fallback: str) -> str:
    """Extract filename from caption: from first letter/digit through .mkv (or media ext),
    keeping everything in between (including emojis, {}, [], ()) while ignoring text before
    the first letter/digit and after the extension."""
    if not caption:
        return fallback
    text = re.sub(r"[\r\n\t]+", " ", str(caption)).strip()
    # Priority 1: .mkv (keep everything from first letter/digit through .mkv)
    m = re.search(r"([A-Za-z0-9].*?\.mkv)(?=\s|$|[^A-Za-z0-9])", text, re.I)
    if not m:
        m = re.search(r"([A-Za-z0-9].*?\.mkv)", text, re.I)
    if not m:
        # Priority 2: other common video/audio extensions
        m = re.search(
            r"([A-Za-z0-9].*?\.(?:mp4|avi|mov|webm|m4v|ts|m2ts|mpg|mpeg|wmv|flv|3gp|mp3|m4a|flac|wav|aac|ogg))(?=\s|$|[^A-Za-z0-9])",
            text,
            re.I,
        )
    if m:
        return m.group(1).strip()
    return fallback


async def find_catalog_page(slug_or_title: str) -> dict | None:
    """Resolve a catalog page by slug (exact, then case-insensitive) or title fragment.

    Searches the bot DATABASE_NAME first, then alternate names Vercel may use
    (tg_media_bot / animovieszoneflix) so website pages are findable even if env differs slightly.
    """
    from app.database.connection import client as mongo_client

    raw = (slug_or_title or "").strip()
    if not raw:
        return None
    slug = raw.lower().strip("/")
    title_q = re.sub(r"[-_]+", " ", slug).strip()

    primary_name = getattr(settings, "DATABASE_NAME", None) or "tg_media_bot"
    names = []
    for n in (primary_name, "tg_media_bot", "animovieszoneflix"):
        if n and n not in names:
            names.append(n)

    for db_name in names:
        try:
            coll = mongo_client[db_name]["catalog_pages"]
        except Exception:
            continue
        page = await coll.find_one({"slug": slug})
        if page:
            page["_db_name"] = db_name
            return page
        page = await coll.find_one({"slug": {"$regex": f"^{re.escape(slug)}$", "$options": "i"}})
        if page:
            page["_db_name"] = db_name
            return page
        if title_q:
            page = await coll.find_one({"title": {"$regex": re.escape(title_q), "$options": "i"}})
            if page:
                page["_db_name"] = db_name
                return page
    return None


async def catalog_page_suggestions(query: str, limit: int = 8) -> list[str]:
    """Return short suggestion lines when a page lookup fails (searches primary + alternate DBs)."""
    from app.database.connection import client as mongo_client

    q = (query or "").strip()
    lines: list[str] = []
    seen_slugs: set[str] = set()
    primary_name = getattr(settings, "DATABASE_NAME", None) or "tg_media_bot"
    names = []
    for n in (primary_name, "tg_media_bot", "animovieszoneflix"):
        if n and n not in names:
            names.append(n)
    try:
        filt: dict = {}
        if q:
            safe = re.escape(re.sub(r"[-_]+", " ", q.lower()))
            filt = {
                "$or": [
                    {"slug": {"$regex": re.escape(q), "$options": "i"}},
                    {"title": {"$regex": safe, "$options": "i"}},
                ]
            }
        for db_name in names:
            try:
                coll = mongo_client[db_name]["catalog_pages"]
                cursor = coll.find(filt or {}, {"slug": 1, "title": 1, "published": 1}).sort("updated_at", -1).limit(limit)
                async for doc in cursor:
                    slug = doc.get("slug") or ""
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)
                    pub = "✓" if doc.get("published") else "draft"
                    lines.append(f"• `{slug}` — {doc.get('title') or '?'} ({pub}) [{db_name}]")
                    if len(lines) >= limit:
                        return lines
            except Exception:
                continue
    except Exception as e:
        logger.warning("catalog suggestions failed: %s", e)
    return lines


def _clean_group_heading(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"^\d+[\.\)]\s*", "", s).strip()
    return s


def parse_groups_chunk(
    text: str,
    box: str = "watch",
    *,
    pending_group: dict | None = None,
    pending_button_name: str | None = None,
    last_group: dict | None = None,
) -> tuple[list[dict], int, dict | None, str | None]:
    """
    Stateful parser for /addgroups supporting:
    - Split Telegram messages (e.g. group heading at end of msg 1, buttons in msg 2)
    - Button-only messages (attaches to pending_group, last_group, or creates default group)
    - Split button label/URL across lines or messages ("Label:\\nhttps://...")
    - Multiple formats: "Name: URL", "Name - URL", "Name | URL", "[Name](URL)", bare URL
    Returns: (new_groups, appended_to_last_count, next_pending_group, next_pending_button_name)
    """
    new_groups: list[dict] = []
    appended_to_last = 0
    current: dict | None = dict(pending_group) if pending_group else None
    if current is not None:
        current["buttons"] = list(current.get("buttons") or [])
    using_last_group = False
    pending_btn: str | None = (pending_button_name or "").strip() or None
    default_group_name = "Watch Links" if box == "watch" else "Download Links"

    def _commit_current() -> None:
        nonlocal current, using_last_group
        if current and current.get("buttons") and not using_last_group:
            new_groups.append(current)
        current = None
        using_last_group = False

    def _ensure_target_group() -> dict:
        nonlocal current, using_last_group
        if current is not None:
            return current
        if last_group is not None and not new_groups:
            current = last_group
            using_last_group = True
            return current
        current = {"box": box, "name": default_group_name, "buttons": []}
        using_last_group = False
        return current

    def _add_button(bname: str, burl: str) -> None:
        nonlocal appended_to_last
        tgt = _ensure_target_group()
        tgt.setdefault("buttons", []).append({"name": bname.strip(), "url": burl.strip()})
        if using_last_group:
            appended_to_last += 1

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # 1. Markdown link: [Button Name](https://...)
        md_m = re.match(r"^\[([^\]]+)\]\((https?://[^\s)]+)\)\s*$", line, re.I)
        if md_m:
            pending_btn = None
            _add_button(md_m.group(1), md_m.group(2))
            continue

        # 2. Button with separator: "Name: URL", "Name - URL", "Name | URL", "Name => URL"
        bm = re.match(r"^(.+?)\s*(?:[:：\|]|=>|[-–—])\s*(https?://\S+)\s*$", line, re.I)
        if bm:
            pending_btn = None
            bname = bm.group(1).strip()
            burl = bm.group(2).strip()
            if bname and burl:
                _add_button(bname, burl)
                continue

        # 3. Bare URL (may complete a pending_btn from previous line/message)
        um = re.match(r"^(https?://\S+)\s*$", line, re.I)
        if um:
            burl = um.group(1).strip()
            bname = pending_btn or ("Watch" if box == "watch" else "Download")
            pending_btn = None
            _add_button(bname, burl)
            continue

        # 4. Numbered group header: "1. Group Name" or "1) Group Name"
        gm = re.match(r"^\d+[\.\)]\s*(.+)$", line)
        if gm:
            pending_btn = None
            _commit_current()
            gname = gm.group(1).strip()
            current = {"box": box, "name": gname or default_group_name, "buttons": []}
            using_last_group = False
            continue

        # 5. Split button label ending with ":" / "|" / "-" (waiting for URL on next line/message)
        split_btn_m = re.match(r"^(.+?)\s*[:：\|]\s*$", line)
        if split_btn_m and (current is not None or last_group is not None):
            cand = split_btn_m.group(1).strip()
            if cand and not cand.lower().startswith("group"):
                pending_btn = cand
                continue

        # 6. Plain text line without URL -> treat as a (possibly unnumbered) group header
        pending_btn = None
        if current is None or current.get("buttons"):
            _commit_current()
            current = {"box": box, "name": _clean_group_heading(line) or default_group_name, "buttons": []}
            using_last_group = False
        else:
            # Consecutive header line before any buttons were added
            current["name"] = _clean_group_heading(line) or current["name"]

    next_pending_group: dict | None = None
    if current is not None:
        if current.get("buttons"):
            if not using_last_group:
                new_groups.append(current)
        elif not using_last_group:
            next_pending_group = current

    return new_groups, appended_to_last, next_pending_group, pending_btn


def parse_groups_text(text: str, box: str = "watch") -> list[dict]:
    """Parse admin group/button text into structured groups."""
    new_groups, _, _, _ = parse_groups_chunk(text, box=box)
    return new_groups


async def is_access_allowed(user_id: int) -> bool:
    config = await db.site_settings.find_one({"_id": "runtime"}) or {}
    mode = config.get("access_mode", "all")
    if mode == "owners":
        return user_id == settings.OWNER_ID
    if mode == "admins":
        return user_id == settings.OWNER_ID or user_id in settings.admin_list
    return True


async def setup_bot_commands(bot):
    """Register all bot commands in the Telegram menu so they appear under the / button."""
    try:
        commands = [
            BotCommand("start", "Start / help"),
            BotCommand("addbots", "Add unlimited bot tokens to boost download speed (admin)"),
            BotCommand("addproxies", "Add & verify bulk/manual streaming proxies (admin)"),
            BotCommand("shorteners", "Manage link shorteners and key expiry (admin)"),
            BotCommand("link", "Generate download and watch links for media (admin)"),
            BotCommand("panel", "Open control panel (admin)"),
            BotCommand("manage", "Edit website pages and bot settings (admin)"),
            BotCommand("username", "Set website panel username (admin)"),
            BotCommand("password", "Set website panel password (admin)"),
            BotCommand("backendurl", "Set backend / ngrok URL (admin)"),
            BotCommand("baseurl", "Set primary / ngrok URL (admin)"),
            BotCommand("duckdns", "Configure DuckDNS dynamic DNS (admin)"),
            BotCommand("dynv6", "Configure Dynv6 dynamic DNS (admin)"),
            BotCommand("dynu", "Dynu DDNS/API status, guide, test & off (admin)"),
            BotCommand("dynuhost", "Set Dynu hostname (admin)"),
            BotCommand("dynukey", "Set Dynu API Key auth (admin)"),
            BotCommand("dynuoauth", "Set Dynu OAuth2 client ID & secret (admin)"),
            BotCommand("dynuuser", "Set Dynu DDNS username (admin)"),
            BotCommand("dynupass", "Set Dynu DDNS password (admin)"),
            BotCommand("ip", "Get VPS public IP for DuckDNS (admin)"),
            BotCommand("filestore", "Set FileStore bot for deep-link downloads (admin)"),
            BotCommand("miniapp", "Configure Website Mini App bot & force subscribe (admin)"),
            BotCommand("button", "Post messages with colored URL buttons to channel (admin)"),
            BotCommand("ubdate", "Manually post an existing page to /autoubdate channels (admin)"),
            BotCommand("fspanel", "FileStore panel: admins, fsub, auto-delete (admin)"),
            BotCommand("genlink", "Reply to file/message for deep link (admin)"),
            BotCommand("stats", "FileStore & bot statistics (admin)"),
            BotCommand("traffic", "Real-time traffic & usage dashboard (admin)"),
            BotCommand("apk", "Send latest app APK to admin (admin)"),
            BotCommand("categories", "Manage categories (admin)"),
            BotCommand("edit", "Open page editor (admin)"),
            BotCommand("search", "Search catalog (admin)"),
            BotCommand("broadcast", "Broadcast message (admin)"),
            BotCommand("ban", "Ban a user (admin)"),
            BotCommand("unban", "Unban a user (admin)"),
            BotCommand("autodel", "Auto-delete settings (admin)"),
            BotCommand("addgroups", "Add download/watch groups to a page (admin)"),
            BotCommand("done", "Save collected /addgroups items to page (admin)"),
            BotCommand("changeposter", "Change home grid or page poster image (admin)"),
            BotCommand("del", "Delete a website page by link, title, or slug (admin)"),
            BotCommand("save", "Backup or restore full project data (admin)"),
            BotCommand("batch", "Generate links for a message ID range (admin)"),
            BotCommand("mixbatch", "One watch link for range with custom part names (admin)"),
            BotCommand("skip", "Use default part names in active /mixbatch (admin)"),
            BotCommand("cancel", "Cancel any active multi-step bot session (admin)"),
            BotCommand("ss", "Generate screenshots"),
            BotCommand("sv", "Generate sample video"),
            BotCommand("mi", "MediaInfo for a file"),
        ]
        await bot.set_bot_commands(commands)
        logger.info("Bot commands registered successfully (%d cmds)", len(commands))
    except Exception:
        logger.exception("Failed to register bot commands")


def _build_addbots_summary_and_kb() -> tuple[str, InlineKeyboardMarkup]:
    helper_list = session_manager.list_helper_bots()
    total_clients = len(session_manager.get_all_clients())
    if helper_list:
        lines = []
        for idx, b in enumerate(helper_list, start=1):
            status_icon = "🟢" if b.get("connected") else "🔴"
            uname = f"@{b['username']}" if b.get("username") else b.get("first_name") or f"ID {b['bot_id']}"
            ch_ok = b.get("channel_ok")
            ch_badge = " · ✅ Channel OK" if ch_ok is True else (" · ⚠️ Private Channel: Add Bot as Member/Admin" if ch_ok is False else "")
            lines.append(f"{idx}. {status_icon} **{html.escape(uname)}** (`{b['bot_id']}`){ch_badge}")
        bots_text = "\n".join(lines)
    else:
        bots_text = "_No extra helper bots added yet._"

    channel_note = (
        f"📌 **Storage Channel (`CHANNEL_ID`):** `{settings.CHANNEL_ID}`\n"
        "> *(Public channels & groups work automatically with no admin needed! For private storage channels, add helper bots as members/admins.)*"
        if settings.CHANNEL_ID
        else "💡 **Tip:** Set `CHANNEL_ID` in `.env` and add your helper bots as admins in that channel so all helper bots can parallel-stream user uploads!"
    )

    text = (
        "🚀 **Multi-Bot Download Speed Booster (`/addbots`)**\n\n"
        f"> ⚡ **Active Streaming Clients Pool:** `{total_clients}`\n"
        f"> 🤖 **Added Helper Bots:** `{len(helper_list)}` (Unlimited supported)\n\n"
        f"**Connected Helper Bots:**\n{bots_text}\n\n"
        f"{channel_note}\n\n"
        "Click **➕ Add Bot Token** below to add one or more bot tokens and boost download speed:"
    )

    rows = [
        [build_button("➕ Add Bot Token", callback_data="addbots:add")],
    ]
    if helper_list:
        rows.append([
            build_button("🗑️ Remove a Bot", callback_data="addbots:remove_menu"),
            build_button("🔄 Refresh Status", callback_data="addbots:refresh"),
        ])
    else:
        rows.append([build_button("🔄 Refresh Status", callback_data="addbots:refresh")])
    return text, _kb(rows)


async def _process_and_save_bot_tokens(raw_text: str, user_id: int) -> tuple[list[dict], list[str]]:
    tokens = list(dict.fromkeys(_BOT_TOKEN_PATTERN.findall(raw_text or "")))
    added = []
    errors = []
    for tok in tokens:
        try:
            meta = await session_manager.add_helper_bot(tok, added_by=user_id, persist=True)
            added.append(meta)
        except Exception as exc:
            masked = tok.split(":", 1)[0] + ": ***"
            errors.append(f"`{masked}` → {html.escape(str(exc))}")
    return added, errors

async def _build_addproxies_summary_and_kb() -> tuple[str, InlineKeyboardMarkup]:
    proxies = await list_working_proxies()
    helper_list = session_manager.list_helper_bots()
    proxied_bots = sum(1 for b in helper_list if b.get("proxy"))
    if proxies:
        preview_lines = []
        for idx, p in enumerate(proxies[:10], start=1):
            lat = f" · `{p['latency_ms']} ms`" if p.get("latency_ms") else ""
            preview_lines.append(f"{idx}. 🟢 `{html.escape(mask_proxy_display(p))}`{lat}")
        if len(proxies) > 10:
            preview_lines.append(f"…and `{len(proxies) - 10}` more working proxies.")
        proxies_text = "\n".join(preview_lines)
    else:
        proxies_text = "_No working proxies stored yet (streaming uses direct VPS IP)._"

    text = (
        "🌐 **Streaming Proxies Manager (`/addproxies`)**\n\n"
        f"> 🟢 **Working Proxies Stored:** `{len(proxies)}` *(Unlimited supported)*\n"
        f"> 🤖 **Helper Bots Using Proxies:** `{proxied_bots}/{len(helper_list)}`\n\n"
        f"**Active Working Proxies:**\n{proxies_text}\n\n"
        "**How to Add Proxies:**\n"
        "• Reply `/addproxies` to a `.txt` bulk proxy file or message\n"
        "• Or send `/addproxies socks5://user:pass@ip:port`\n"
        "• Formats: `socks5://`, `socks4://`, `http://`, `ip:port:user:pass`, `ip:port`\n"
        "• *Dead/non-working proxies are automatically rejected & deleted.*"
    )
    rows = [
        [build_button("➕ Add Proxies", callback_data="addproxies:add")],
    ]
    if proxies:
        rows.append([
            build_button("🔍 Check & Delete Dead", callback_data="addproxies:check"),
            build_button("📋 View All", callback_data="addproxies:list"),
        ])
        rows.append([
            build_button("🗑️ Clear All", callback_data="addproxies:clear"),
            build_button("🔄 Refresh", callback_data="addproxies:refresh"),
        ])
    else:
        rows.append([build_button("🔄 Refresh", callback_data="addproxies:refresh")])
    return text, _kb(rows)


async def _extract_text_from_proxy_document(client, message: Message) -> str:
    doc = message.document
    if not doc:
        return ""
    if getattr(doc, "file_size", 0) and doc.file_size > 10 * 1024 * 1024:
        raise ValueError("Proxy file is too large (max 10 MB).")
    bio = await client.download_media(message, in_memory=True)
    if bio is None:
        raise ValueError("Could not download the proxy file from Telegram.")
    if hasattr(bio, "getvalue"):
        raw_bytes = bio.getvalue()
    elif isinstance(bio, (bytes, bytearray)):
        raw_bytes = bytes(bio)
    elif isinstance(bio, str) and os.path.isfile(bio):
        with open(bio, "rb") as fp:
            raw_bytes = fp.read()
        try:
            os.remove(bio)
        except Exception:
            pass
    else:
        raw_bytes = b""
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return raw_bytes.decode("latin-1", errors="ignore")


async def _process_and_verify_proxies(raw_text: str, user_id: int, status_msg: Message) -> None:
    parsed = parse_proxies_bulk(raw_text)
    if not parsed:
        await status_msg.edit_text(
            "❌ **No valid proxy entries found.**\n\n"
            "Supported formats:\n"
            "• `socks5://user:pass@1.2.3.4:1080`\n"
            "• `http://user:pass@1.2.3.4:8080`\n"
            "• `1.2.3.4:1080:user:pass`\n"
            "• `1.2.3.4:1080`",
            reply_markup=_kb([
                [build_button("➕ Try Again", callback_data="addproxies:add")],
                [build_button("📋 Proxy Panel", callback_data="addproxies:refresh")],
            ]),
        )
        return

    await status_msg.edit_text(
        f"🔍 **Testing `{len(parsed)}` {'proxy' if len(parsed) == 1 else 'proxies'} against Telegram DC...**\n"
        "> *Only working proxies will be kept; non-working proxies will be deleted automatically.*"
    )
    working, failed = await verify_proxies_batch(parsed, concurrency=40, timeout=6.0)
    added_new, updated_existing = await save_working_proxies(working, added_by=user_id)
    deleted_existing = await delete_proxies([item for item, _ in failed])
    reload_info = await session_manager.apply_proxies_to_helper_bots()
    total_working = len(await list_working_proxies())

    lines = [
        "🌐 **Proxy Verification Complete**\n",
        f"• 📥 **Parsed:** `{len(parsed)}`",
        f"• 🟢 **Working Kept:** `{len(working)}` (`{added_new}` new, `{updated_existing}` updated)",
        f"• 🗑️ **Dead Rejected/Deleted:** `{len(failed)}` (`{deleted_existing}` removed from DB)",
        f"• 📦 **Total Working Proxies Stored:** `{total_working}`",
        f"• 🤖 **Helper Bots Reloaded:** `{reload_info.get('restarted', 0)}`",
    ]
    if working:
        lines.append("\n**Fastest Working Proxies:**")
        for p in working[:5]:
            lines.append(f"• 🟢 `{html.escape(mask_proxy_display(p))}` (`{p['latency_ms']} ms`)")
    if failed:
        lines.append("\n**Sample Rejected/Deleted:**")
        for p, reason in failed[:3]:
            lines.append(f"• 🔴 `{html.escape(mask_proxy_display(p))}` — {html.escape(str(reason)[:60])}")

    await status_msg.edit_text(
        "\n".join(lines),
        reply_markup=_kb([
            [build_button("➕ Add More Proxies", callback_data="addproxies:add")],
            [build_button("📋 View Proxy Panel", callback_data="addproxies:refresh")],
        ]),
    )



def register_handlers(bot):
    install_bot_api_colored_buttons(bot, settings.BOT_TOKEN)
    register_autobot_admin_handlers(bot)
    _ensure_autodelete_sweeper()
    """Register cbgram (Pyrogram-compatible) handlers on the bot client."""

    def _format_expiry_label(sec: int) -> str:
        sec = max(1, int(sec or 300))
        if sec % 86400 == 0:
            return f"{sec}s ({sec // 86400}d)"
        if sec % 3600 == 0:
            return f"{sec}s ({sec // 3600}h)"
        if sec % 60 == 0:
            return f"{sec}s ({sec // 60}m)"
        return f"{sec}s"

    async def _show_shortener_settings(message, edit: bool = False):
        cfg = await db.site_settings.find_one({"_id": "shortener_config"}) or {}
        providers = [x for x in (cfg.get("shorteners") or []) if isinstance(x, dict)]
        state = "🟢 Enabled" if cfg.get("enabled") else "🔴 Disabled"
        exp_sec = int(cfg.get("expiry_seconds") or 300)
        lines = [
            "🔗 <b>Shortener Settings</b>",
            f"Status: {state}",
            f"Configured: <b>{len(providers)}</b>",
            f"Verification expiry: <code>{_format_expiry_label(exp_sec)}</code>",
        ]
        rows = [
            [build_button("🔴 Disable" if cfg.get("enabled") else "🟢 Enable", callback_data="shrt:toggle")],
            [build_button("➕ Add", callback_data="shrt:add"), build_button("⏱ Expiry Time", callback_data="shrt:expiry")],
        ]
        for i, item in enumerate(providers):
            url = html.escape(str(item.get("url", "")))
            lines.append(f"{i + 1}. <code>{url}</code>")
            rows.append([build_button(f"🗑 Delete #{i + 1}", callback_data=f"shrt:delete:{i}")])
        if not providers:
            lines.append("No shorteners configured yet.")
        rows.append([build_button("🔄 Refresh", callback_data="shrt:refresh")])
        text = "\n".join(lines)
        kb = _kb(rows)
        if edit:
            try:
                await message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
                return
            except Exception:
                pass
        await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)

    @bot.on_message(filters.command("shorteners") & filters.private)
    async def shorteners_command(client, message: Message):
        if not message.from_user or not _is_admin_user(message.from_user.id):
            return await message.reply("🚫 Admins only.")
        await _show_shortener_settings(message, edit=False)

    @bot.on_callback_query(filters.regex(r"^shrt:(toggle|add|expiry|refresh|delete:\d+)$"))
    async def shortener_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)
        action = callback.data.split(":", 1)[1]
        cfg = await db.site_settings.find_one({"_id": "shortener_config"}) or {
            "_id": "shortener_config", "enabled": False, "shorteners": [], "expiry_seconds": 300
        }
        if action.startswith("delete:"):
            try:
                index = int(action.split(":", 1)[1])
            except (TypeError, ValueError):
                return await callback.answer("Invalid shortener selection", show_alert=True)
            providers = list(cfg.get("shorteners") or [])
            if index < 0 or index >= len(providers):
                await callback.answer("That shortener was already removed. Refreshing…", show_alert=True)
            else:
                removed = providers.pop(index)
                await db.site_settings.update_one(
                    {"_id": "shortener_config"},
                    {"$set": {"shorteners": providers}},
                    upsert=True,
                )
                await callback.answer("Shortener deleted")
                logger.info("Admin %s deleted configured shortener %s", user.id, removed.get("url", "<unknown>"))
            await _show_shortener_settings(callback.message, edit=True)
            return

        if action == "toggle":
            new_enabled = not bool(cfg.get("enabled", False))
            await db.site_settings.update_one(
                {"_id": "shortener_config"},
                {
                    "$set": {
                        "enabled": new_enabled,
                        "shorteners": list(cfg.get("shorteners") or []),
                        "expiry_seconds": int(cfg.get("expiry_seconds") or 300),
                    }
                },
                upsert=True,
            )
            logger.info("Admin %s set shortener enabled=%s", user.id, new_enabled)
            await callback.answer("Enabled" if new_enabled else "Disabled")
            await _show_shortener_settings(callback.message, edit=True)
            return

        if action == "add":
            _awaiting_shortener[user.id] = "url"
            _shortener_draft.pop(user.id, None)
            await callback.answer()
            return await callback.message.reply(
                "Send the shortener API URL (or /cancel to abort).\n"
                "Example: <code>https://shortlinkgenerator.onrender.com/api</code>",
                parse_mode=ParseMode.HTML,
            )

        if action == "expiry":
            _awaiting_shortener[user.id] = "expiry"
            await callback.answer()
            return await callback.message.reply(
                "Send verification expiry, e.g. <code>300s</code>, <code>5m</code>, <code>2h</code>, <code>1d</code>, or <code>300</code> (or /cancel).",
                parse_mode=ParseMode.HTML,
            )

        await callback.answer("Refreshed")
        await _show_shortener_settings(callback.message, edit=True)

    @bot.on_message(filters.command("start") & filters.private)
    async def start_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        user_id = user.id
        _awaiting_bot_token_admins.discard(user_id)
        access_cfg = await db.site_settings.find_one({"_id": "runtime"}) or {}
        access_mode = access_cfg.get("access_mode", "all")
        if access_mode == "owners" and user_id != settings.OWNER_ID:
            return await message.reply("🔒 This bot is currently restricted to its owner.")
        if access_mode == "admins" and not _is_admin_user(user_id):
            return await message.reply("🔒 This bot is currently restricted to administrators.")

        user_data = await users_col.find_one({"user_id": user_id})
        if user_data and user_data.get("is_banned"):
            return await message.reply(
                "🚫 **Access Suspended**\n\n"
                "> Your account has been banned from using this service.\n"
                "> Contact support if you believe this is a mistake."
            )

        if not user_data:
            new_user = User(
                user_id=user_id,
                username=user.username,
                first_name=user.first_name,
                last_name=user.last_name,
            )
            await users_col.insert_one(new_user.dict())
            if settings.CHANNEL_ID:
                try:
                    name = f"{user.first_name or ''} {user.last_name or ''}".strip()
                    await client.send_message(
                        settings.CHANNEL_ID,
                        f"👤 **#NewUser Alert**\n\n"
                        f"> 🆔 **ID:** `{user_id}`\n"
                        f"> 📛 **Name:** {name}\n"
                        f"> 🌐 **Username:** @{user.username or 'N/A'}",
                    )
                except Exception as e:
                    logger.error("Error sending new user log: %s", e)

        # ── FileStore deep-link: /start <short_code> or /start file_<short_code> ──
        # Users open t.me/Bot?start=file_CODE and receive the file + Watch/Download buttons.
        # Messages auto-delete after 5 minutes.
        payload = ""
        try:
            parts = (message.text or "").split(maxsplit=1)
            if len(parts) > 1:
                payload = parts[1].strip()
        except Exception:
            payload = ""
        if payload and payload.startswith(("sa_", "p_", "h_")):
            return await _deliver_miniapp_open_button(
                client, user_id, payload=payload, reply_target=message, verified_banner=True
            )
        if payload and payload.lower().startswith(("grp_", "batch_")):
            gtok = payload.split("_", 1)[1].strip()
            if gtok and not _is_duplicate_fs_delivery(user_id, "grp_" + gtok):
                await record_filestore_user(message.from_user, delivered=False)
                fsub_ok, invite_rows, body = await check_fsub_status(client, user_id, payload_code=f"grp_{gtok}")
                if not fsub_ok:
                    _msg_text = body if is_banned_fsub_result(body, invite_rows) else (body + "\n\n> Join all channels, then tap **🔄 Try Again** to get your files.")
                    return await message.reply(
                        _msg_text,
                        reply_markup=_kb(invite_rows) if invite_rows else None,
                    )
                cnt, b_err = await _fs_show_bundle_entry(client, user_id, gtok, message)
                if cnt > 0:
                    await record_filestore_user(message.from_user, delivered=True)
                    return
                if cnt == -1:
                    return await message.reply("❌ Files not found or bundle expired.")
                return await message.reply(
                    f"❌ <b>Could not deliver files:</b> <code>{html.escape(str(b_err or 'Unknown error')[:200])}</code>",
                    parse_mode=ParseMode.HTML,
                )
            return
        if payload:
            code = payload
            if code.lower().startswith("file_"):
                code = code[5:]
            code = code.strip()
            if code:
                file_data = await _fs_get_file_cached(code)
                if file_data:
                    if _is_duplicate_fs_delivery(user_id, code):
                        return
                    await record_filestore_user(message.from_user, delivered=False)
                    fsub_ok, invite_rows, body = await check_fsub_status(client, user_id, payload_code=code)
                    if not fsub_ok:
                        _msg_text = body if is_banned_fsub_result(body, invite_rows) else (body + "\n\n> Join all channels, then tap **🔄 Try Again** to get your file.")
                        return await message.reply(
                            _msg_text,
                            reply_markup=_kb(invite_rows) if invite_rows else None,
                        )
                    try:
                        ok = await deliver_filestore_file(client, user_id, file_data, message)
                        if ok:
                            await _send_autodelete_notice(client, user_id, message)
                            await record_filestore_user(message.from_user, delivered=True)
                            return
                        return await message.reply(
                            "❌ **Could not deliver this file**\n\n"
                            "> Possible causes:\n"
                            "> • The bot cannot access the **source** channel/message (add the bot as a member/admin there)\n"
                            "> • The original message was deleted from Telegram\n"
                            "> • The file_id expired — re-run `/batch` or `/link` on the source\n\n"
                            "> The storage channel (`CHANNEL_ID`) is **optional**. Access to the source chat is enough."
                        )
                    except Exception as e:
                        logger.exception("FileStore delivery failed for short_code=%s: %s", code, e)
                        err = html.escape(str(e)[:220])
                        return await message.reply(
                            "❌ <b>Could not deliver this file</b>\n\n"
                            f"<code>{err}</code>\n\n"
                            "Possible causes:\n"
                            "• Bot cannot access the <b>source</b> channel/message (add bot as member/admin there)\n"
                            "• Original message was deleted from Telegram\n"
                            "• file_id expired — re-run <code>/batch</code> or <code>/genlink</code> on the source",
                            parse_mode=ParseMode.HTML,
                        )
                else:
                    # Unknown code — fall through to normal greeting (avoid leaking existence)
                    pass

        _fsub_ok, invite_rows, body = await check_fsub_status(client, user_id)
        if not _fsub_ok:
            _msg_text = body if is_banned_fsub_result(body, invite_rows) else (body + "\n\n> Then send /start again.")
            return await message.reply(
                _msg_text,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )

        first_name = user.first_name or "User"
        mention = f"[{first_name}](tg://user?id={user_id})"
        greeting = get_ist_greeting()
        start_text = (
            f"👑 **{greeting}, {mention}!**\n\n"
            f"> ⚡ **Welcome to Premium Direct Link & Streaming Service**\n"
            f">\n"
            f"> 🚀 *Upload or forward any Telegram file to generate ultra-fast direct download & streaming links instantly.*\n"
            f">\n"
            f"> 📸 `/ss` reply to media → screenshots\n"
            f"> 🎬 `/sv` reply to media → sample video\n"
            f"> 📊 `/mi` reply to media → MediaInfo"
        )
        await message.reply(
            start_text,
            reply_markup=_kb([[build_button("📢 Join Updates Channel", url=settings.UPDATE_CHANNEL_URL)]]),
        )

    # ─── /addbots Command & Interactive Inline Button Flow ────────────────────

    @bot.on_message(filters.command("help") & filters.private)
    async def main_help_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        await refresh_runtime_admin_cache()
        is_adm = _is_admin_user(user.id)
        lines = [
            "📖 <b>Bot Commands</b>\n",
            "• /start — Home &amp; quick status",
            "• /ping — Check bot latency",
            "• /help — Show this help menu",
        ]
        if is_adm:
            lines.extend([
                "\n<b>Admin Commands:</b>",
                "• /search &lt;name&gt; — Search TMDB &amp; create page",
                "• /addgroups &lt;name&gt; — Add Watch/Download buttons to page",
                "• /ubdate &lt;page/slug&gt; — Manually post page to /autoubdate channels",
                "• /autoubdate — Configure Auto-Update channels",
                "• /button — Custom colored-button channel post builder",
                "• /filestore — Configure FileStore bot",
                "• /miniapp — Configure Mini App &amp; Force Subscribe",
                "• /fspanel — Admins, FSub &amp; Auto-Delete settings",
                "• /panel — Web admin panel credentials &amp; URL",
            ])
        await message.reply("\n".join(lines), parse_mode=ParseMode.HTML)

    @bot.on_message(filters.command("ping") & filters.private)
    async def main_ping_handler(client, message: Message):
        import time
        t0 = time.monotonic()
        m = await message.reply("🏓 Pinging…")
        ms = int((time.monotonic() - t0) * 1000)
        await m.edit_text(f"🏓 <b>Pong!</b> <code>{ms} ms</code>", parse_mode=ParseMode.HTML)

    @bot.on_message(filters.command("addbots") & filters.private)
    async def addbots_command_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access** — Only bot admins can manage helper bots.")

        raw = (message.text or "").strip()
        parts = raw.split(maxsplit=1)
        # If the admin passed tokens directly with /addbots <token1> <token2>...
        if len(parts) > 1 and _BOT_TOKEN_PATTERN.search(parts[1]):
            try:
                await message.delete()
            except Exception:
                pass
            status_msg = await message.reply("⚡ **Validating & starting helper bot tokens...**")
            added, errors = await _process_and_save_bot_tokens(parts[1], user.id)
            summary_lines = []
            if added:
                summary_lines.append(f"✅ **Added & Started {len(added)} Helper {'Bot' if len(added) == 1 else 'Bots'}:**")
                for m in added:
                    summary_lines.append(f"• @{html.escape(m.get('username') or '')} (`{m['bot_id']}`)")
            if errors:
                summary_lines.append("\n⚠️ **Failed Tokens:**")
                summary_lines.extend(f"• {e}" for e in errors)
            summary_lines.append(f"\n🚀 **Total Active Download Booster Clients:** `{len(session_manager.get_all_clients())}`")
            return await status_msg.edit_text(
                "\n".join(summary_lines),
                reply_markup=_kb([
                    [build_button("➕ Add More Bot Tokens", callback_data="addbots:add")],
                    [build_button("📋 View All Helper Bots", callback_data="addbots:refresh")],
                ]),
            )

        text, kb = _build_addbots_summary_and_kb()
        await message.reply(text, reply_markup=kb)

    @bot.on_callback_query(filters.regex(r"^addbots:"))
    async def addbots_callback_handler(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("🚫 Admins only", show_alert=True)

        action = (callback.data or "").split(":", 1)[1]

        if action == "add":
            _awaiting_bot_token_admins.add(user.id)
            await callback.answer("Send the Bot Token now")
            return await callback.message.edit_text(
                "🤖 **Add Helper Bot Token (Unlimited)**\n\n"
                "> Send the **Bot Token** from @BotFather now (e.g. `123456789:ABCdefGHIjklMNOpqrsTUVwxyz`).\n"
                "> 💡 *You can send a single token or paste multiple bot tokens at once (separated by spaces or newlines).* \n\n"
                "All added bots are saved to MongoDB and used in parallel to boost download & streaming speeds.",
                reply_markup=_kb([[build_button("❌ Cancel", callback_data="addbots:cancel")]]),
            )

        if action == "cancel":
            _awaiting_bot_token_admins.discard(user.id)
            await callback.answer("Cancelled")
            text, kb = _build_addbots_summary_and_kb()
            return await callback.message.edit_text(text, reply_markup=kb)

        if action == "refresh":
            _awaiting_bot_token_admins.discard(user.id)
            await session_manager.load_saved_helper_bots()
            await callback.answer("Refreshed helper bot pool")
            text, kb = _build_addbots_summary_and_kb()
            return await callback.message.edit_text(text, reply_markup=kb)

        if action == "remove_menu":
            helper_list = session_manager.list_helper_bots()
            if not helper_list:
                await callback.answer("No helper bots to remove", show_alert=True)
                text, kb = _build_addbots_summary_and_kb()
                return await callback.message.edit_text(text, reply_markup=kb)
            rows = []
            for b in helper_list:
                uname = f"@{b['username']}" if b.get("username") else f"ID {b['bot_id']}"
                rows.append([build_button(f"🗑️ Remove {uname}", callback_data=f"addbots:del:{b['bot_id']}")])
            rows.append([build_button("⬅️ Back", callback_data="addbots:refresh")])
            await callback.answer()
            return await callback.message.edit_text(
                "🗑️ **Remove a Helper Bot**\n\nSelect a bot below to stop and remove it from the download pool:",
                reply_markup=_kb(rows),
            )

        if action.startswith("del:"):
            try:
                bot_id = int(action.split(":", 1)[1])
                await session_manager.remove_helper_bot(bot_id)
                await callback.answer("Helper bot removed")
            except Exception as exc:
                await callback.answer(f"Failed: {exc}", show_alert=True)
            text, kb = _build_addbots_summary_and_kb()
            return await callback.message.edit_text(text, reply_markup=kb)

    async def _maybe_handle_bot_token_input(client, message: Message, user) -> bool:
        """Handle bot token input sent by an admin after clicking [➕ Add Bot Token] in /addbots.

        Returns True if this message was claimed and fully handled (caller must stop),
        False if it should fall through to the next text-input handler (e.g. shorteners,
        ad-free text flows, or a t.me link). This is a plain helper (not a registered
        handler) so that only ONE @bot.on_message(filters.text & filters.private & ~^/)
        handler exists — registering two handlers on the same overlapping filter means
        only the first one ever runs and silently swallows every other admin text input.
        """
        if not user or user.is_bot or not _is_admin_user(user.id):
            return False
        raw_text = (message.text or "").strip()
        if user.id not in _awaiting_bot_token_admins and not _BOT_TOKEN_PATTERN.fullmatch(raw_text):
            return False

        matches = _BOT_TOKEN_PATTERN.findall(raw_text)
        if not matches:
            await message.reply(
                "❌ **No valid Telegram Bot Token detected.**\n\n"
                "Please send a valid Bot Token from @BotFather (format: `123456789:ABCdefGHI...`), or click **Cancel**.",
                reply_markup=_kb([[build_button("❌ Cancel", callback_data="addbots:cancel")]]),
            )
            return True

        _awaiting_bot_token_admins.discard(user.id)
        try:
            await message.delete()
        except Exception:
            pass

        status_msg = await message.reply(f"⚡ **Connecting & saving {len(matches)} helper bot {'token' if len(matches) == 1 else 'tokens'}...**")
        added, errors = await _process_and_save_bot_tokens(raw_text, user.id)

        lines = []
        if added:
            lines.append(f"✅ **Successfully Added {len(added)} Helper {'Bot' if len(added) == 1 else 'Bots'} to the Download Booster Pool:**")
            for m in added:
                lines.append(f"• 🤖 @{html.escape(m.get('username') or '')} (`{m['bot_id']}`)")
        if errors:
            lines.append("\n⚠️ **Could Not Start:**")
            lines.extend(f"• {e}" for e in errors)

        lines.append(f"\n🚀 **Total Active Download Booster Clients:** `{len(session_manager.get_all_clients())}`")
        if settings.CHANNEL_ID:
            lines.append(f"📌 *Public channels/groups work automatically; if your storage channel (`{settings.CHANNEL_ID}`) is private, add helper bots as members/admins.*")

        await status_msg.edit_text(
            "\n".join(lines),
            reply_markup=_kb([
                [build_button("➕ Add Another Bot Token", callback_data="addbots:add")],
                [build_button("📋 View All Helper Bots", callback_data="addbots:refresh")],
            ]),
        )
        return True

    @bot.on_message(filters.command("addproxies") & filters.private)
    async def addproxies_command_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access** — Only bot admins can manage streaming proxies.")

        raw = (message.text or "").strip()
        parts = raw.split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""
        replied = message.reply_to_message

        # Case A: Replying to a bulk proxy document/file
        if replied and replied.document:
            status_msg = await message.reply("📥 **Reading proxy file...**")
            try:
                file_text = await _extract_text_from_proxy_document(client, replied)
            except Exception as exc:
                return await status_msg.edit_text(f"❌ **Failed to read file:** `{html.escape(str(exc))}`")
            return await _process_and_verify_proxies(file_text, user.id, status_msg)

        # Case B: Replying to a message containing proxy list
        if replied and (replied.text or replied.caption) and not arg:
            status_msg = await message.reply("📥 **Parsing proxies from replied message...**")
            return await _process_and_verify_proxies(replied.text or replied.caption or "", user.id, status_msg)

        # Case C: Subcommands (check / list / clear) or manual inline proxies
        if arg:
            low = arg.lower()
            if low in ("check", "prune", "verify"):
                status_msg = await message.reply("🔍 **Re-checking all stored proxies and deleting dead ones...**")
                kept, deleted = await prune_dead_proxies(timeout=6.0)
                reload_info = await session_manager.apply_proxies_to_helper_bots()
                return await status_msg.edit_text(
                    "🔍 **Proxy Health Check Complete**\n\n"
                    f"• 🟢 **Working Kept:** `{len(kept)}`\n"
                    f"• 🗑️ **Dead Deleted:** `{len(deleted)}`\n"
                    f"• 🤖 **Helper Bots Reloaded:** `{reload_info.get('restarted', 0)}`",
                    reply_markup=_kb([[build_button("📋 Proxy Panel", callback_data="addproxies:refresh")]]),
                )
            if low == "clear":
                removed = await clear_all_proxies()
                await session_manager.apply_proxies_to_helper_bots()
                return await message.reply(
                    f"🗑️ **Cleared `{removed}` stored proxies.** Helper bots switched back to direct connection.",
                    reply_markup=_kb([[build_button("➕ Add Proxies", callback_data="addproxies:add")]]),
                )
            if low == "list":
                proxies = await list_working_proxies()
                if not proxies:
                    return await message.reply("📋 **No working proxies stored.** Use `/addproxies` to add some.")
                lines = [f"📋 **Working Proxies (`{len(proxies)}`)**\n"]
                for idx, p in enumerate(proxies[:50], start=1):
                    lat = f" (`{p['latency_ms']} ms`)" if p.get("latency_ms") else ""
                    lines.append(f"{idx}. `{html.escape(mask_proxy_display(p))}`{lat}")
                if len(proxies) > 50:
                    lines.append(f"\n…and `{len(proxies) - 50}` more.")
                return await message.reply("\n".join(lines))

            # Manual inline proxies (single or multi-line, with or without username/password)
            status_msg = await message.reply("📥 **Parsing manual proxies...**")
            return await _process_and_verify_proxies(arg, user.id, status_msg)

        text, kb = await _build_addproxies_summary_and_kb()
        await message.reply(text, reply_markup=kb)

    @bot.on_callback_query(filters.regex(r"^addproxies:"))
    async def addproxies_callback_handler(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("🚫 Admins only", show_alert=True)

        action = (callback.data or "").split(":", 1)[1]

        if action == "add":
            _awaiting_proxy_admins.add(user.id)
            await callback.answer("Send proxies text or file now")
            return await callback.message.edit_text(
                "🌐 **Add Streaming Proxies (Unlimited)**\n\n"
                "Send **one or more proxies** as a text message OR upload a **`.txt` bulk proxy file**.\n\n"
                "**Supported Formats (with or without password):**\n"
                "• `socks5://user:pass@1.2.3.4:1080`\n"
                "• `http://user:pass@1.2.3.4:8080`\n"
                "• `socks4://1.2.3.4:1080`\n"
                "• `1.2.3.4:1080:user:pass`\n"
                "• `1.2.3.4:1080`\n\n"
                "> *All proxies are tested live against Telegram; only working ones are saved and dead ones are automatically deleted.*",
                reply_markup=_kb([[build_button("❌ Cancel", callback_data="addproxies:cancel")]]),
            )

        if action == "cancel":
            _awaiting_proxy_admins.discard(user.id)
            await callback.answer("Cancelled")
            text, kb = await _build_addproxies_summary_and_kb()
            return await callback.message.edit_text(text, reply_markup=kb)

        if action == "refresh":
            _awaiting_proxy_admins.discard(user.id)
            await session_manager.refresh_proxies(prune=False)
            await callback.answer("Refreshed")
            text, kb = await _build_addproxies_summary_and_kb()
            return await callback.message.edit_text(text, reply_markup=kb)

        if action == "check":
            await callback.answer("Checking stored proxies...")
            await callback.message.edit_text("🔍 **Re-checking all stored proxies and deleting dead ones...**")
            kept, deleted = await prune_dead_proxies(timeout=6.0)
            reload_info = await session_manager.apply_proxies_to_helper_bots()
            return await callback.message.edit_text(
                "🔍 **Proxy Health Check Complete**\n\n"
                f"• 🟢 **Working Kept:** `{len(kept)}`\n"
                f"• 🗑️ **Dead Deleted:** `{len(deleted)}`\n"
                f"• 🤖 **Helper Bots Reloaded:** `{reload_info.get('restarted', 0)}`",
                reply_markup=_kb([
                    [build_button("➕ Add More Proxies", callback_data="addproxies:add")],
                    [build_button("⬅️ Back", callback_data="addproxies:refresh")],
                ]),
            )

        if action == "list":
            proxies = await list_working_proxies()
            if not proxies:
                await callback.answer("No proxies stored", show_alert=True)
                text, kb = await _build_addproxies_summary_and_kb()
                return await callback.message.edit_text(text, reply_markup=kb)
            lines = [f"📋 **Working Proxies (`{len(proxies)}` total)**\n"]
            for idx, p in enumerate(proxies[:35], start=1):
                lat = f" (`{p['latency_ms']} ms`)" if p.get("latency_ms") else ""
                lines.append(f"{idx}. `{html.escape(mask_proxy_display(p))}`{lat}")
            if len(proxies) > 35:
                lines.append(f"\n…and `{len(proxies) - 35}` more.")
            await callback.answer()
            return await callback.message.edit_text(
                "\n".join(lines),
                reply_markup=_kb([
                    [build_button("🔍 Check & Delete Dead", callback_data="addproxies:check")],
                    [build_button("⬅️ Back", callback_data="addproxies:refresh")],
                ]),
            )

        if action == "clear":
            removed = await clear_all_proxies()
            await session_manager.apply_proxies_to_helper_bots()
            await callback.answer(f"Cleared {removed} proxies")
            text, kb = await _build_addproxies_summary_and_kb()
            return await callback.message.edit_text(text, reply_markup=kb)

    async def _maybe_handle_proxy_input(client, message: Message, user) -> bool:
        if not user or user.is_bot or not _is_admin_user(user.id):
            return False
        if user.id not in _awaiting_proxy_admins:
            return False
        _awaiting_proxy_admins.discard(user.id)
        status_msg = await message.reply("📥 **Parsing & verifying proxies...**")
        await _process_and_verify_proxies(message.text or message.caption or "", user.id, status_msg)
        return True

    @bot.on_message(filters.command("link") & filters.private)
    async def link_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        command_parts = (message.text or "").split(maxsplit=1)
        if len(command_parts) > 1 and command_parts[1].strip():
            # Process an existing public/private Telegram message URL directly; no storage copy.
            return await telegram_message_link_handler(client, message, raw_override=command_parts[1].strip())
        _awaiting_link_admins.add(user.id)
        await message.reply("📎 Send or forward the Telegram file, video, audio, photo, or document now. I will generate its Download and Watch links. You can also use /link https://t.me/channel/123")

    @bot.on_message((filters.document | filters.video | filters.audio | filters.animation | filters.photo | filters.voice | filters.video_note) & ~filters.channel)
    async def media_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        # /mixbatch file input: extract custom part names from uploaded text file
        if message.document and user.id in _awaiting_mixbatch and _is_admin_user(user.id) and _is_addgroups_text_document(message.document):
            try:
                file_text = await _extract_text_from_proxy_document(client, message)
            except Exception as exc:
                return await message.reply(f"❌ **Failed to read file:** `{html.escape(str(exc))}`")
            if not (file_text or "").strip():
                file_text = (message.caption or "").strip()
            lines = _parse_mixbatch_names(file_text)
            if not lines:
                return await message.reply("⚠️ No part names found in that file. Send one name per line, `/skip`, or `/cancel`.")
            st = _awaiting_mixbatch.get(user.id) or {}
            st.setdefault("names", []).extend(lines)
            total_files = len(st.get("prepared") or [])
            cur_cnt = len(st["names"])
            return await message.reply(
                f"✅ Added <b>{len(lines)}</b> name(s) from file — total <code>{cur_cnt}/{total_files}</code>.\n"
                "Send more names or send <b>/done</b> to generate the MixBatch watch link.",
                parse_mode=ParseMode.HTML,
            )

        # /addgroups file input: extract groups & buttons from uploaded text/json files
        if message.document and user.id in _awaiting_addgroups and _is_admin_user(user.id) and _is_addgroups_text_document(message.document):
            try:
                file_text = await _extract_text_from_proxy_document(client, message)
            except Exception as exc:
                return await message.reply(f"❌ **Failed to read file:** `{html.escape(str(exc))}`")
            if not (file_text or "").strip():
                file_text = (message.caption or "").strip()
            await _ingest_addgroups_text(
                message,
                user.id,
                file_text,
                source_label=(message.document.file_name or "file"),
            )
            return

        # Block stream/download link generation for .txt files; auto-detect & verify proxies for admins
        if message.document:
            _doc_name = (message.document.file_name or "").lower().strip()
            _doc_mime = (message.document.mime_type or "").lower().strip()
            if _doc_name.endswith(".txt") or _doc_mime == "text/plain":
                _was_awaiting_proxy = user.id in _awaiting_proxy_admins
                _awaiting_proxy_admins.discard(user.id)
                if _is_admin_user(user.id):
                    status_msg = await message.reply("📥 **Checking `.txt` file for proxies...**")
                    try:
                        file_text = await _extract_text_from_proxy_document(client, message)
                    except Exception as exc:
                        await status_msg.edit_text(f"❌ **Failed to read `.txt` file:** `{html.escape(str(exc))}`")
                        return
                    if parse_proxies_bulk(file_text) or _was_awaiting_proxy:
                        await _process_and_verify_proxies(file_text, user.id, status_msg)
                        return
                    await status_msg.edit_text(
                        "⚠️ **No proxies detected in this `.txt` file.**\n\n"
                        "> 🚫 Stream and download link generation for `.txt` files is disabled."
                    )
                    return
                await message.reply("🚫 **`.txt` files cannot be used to generate stream or download links.**")
                return
        # /save → Restore: handle ZIP here so media_handler never swallows the upload
        if user.id in _awaiting_restore and message.document:
            fname = (message.document.file_name or "").lower()
            mime = (message.document.mime_type or "").lower()
            if fname.endswith(".zip") or "zip" in mime:
                await _handle_restore_zip(client, message)
                return
        explicit_link_request = user.id in _awaiting_link_admins
        if explicit_link_request:
            _awaiting_link_admins.discard(user.id)

        access_cfg = await db.site_settings.find_one({"_id": "runtime"}) or {}
        access_mode = access_cfg.get("access_mode", "all")
        if access_mode == "owners" and user.id != settings.OWNER_ID:
            return await message.reply("🔒 This bot is currently restricted to its owner.")
        if access_mode == "admins" and not _is_admin_user(user.id):
            return await message.reply("🔒 This bot is currently restricted to administrators.")
        runtime_cfg = await db.site_settings.find_one({"_id": "runtime"}) or {}
        downloads_enabled = runtime_cfg.get("downloads_enabled", True)
        streaming_enabled = runtime_cfg.get("streaming_enabled", True)
        fs_configured = bool((runtime_cfg.get("filestore_bot_username") or "").strip())
        if explicit_link_request:
            downloads_enabled = streaming_enabled = True
        if not downloads_enabled and not streaming_enabled and not fs_configured:
            return await message.reply("🚫 **Service Disabled**\n\n> Downloads and streaming are currently disabled by the administrator.")
        user_data = await users_col.find_one({"user_id": user.id})
        if user_data and user_data.get("is_banned"):
            return await message.reply(
                "🚫 **Access Suspended**\n\n"
                "> Your account has been banned from using this service."
            )

        if not await check_rate_limit(user.id):
            return await message.reply(
                "⏳ **Rate Limit Exceeded**\n\n"
                "> Please wait a few seconds before uploading more files."
            )

        _fsub_ok, invite_rows, body = await check_fsub_status(client, user.id)
        if not _fsub_ok:
            _msg_text = body if is_banned_fsub_result(body, invite_rows) else (body + "\n\n> Then upload your file again.")
            return await message.reply(
                _msg_text,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )

        detecting_msg = await message.reply("⚡ **Analyzing media & preparing instant links...**")

        file_name = "file"
        file_size = 0
        mime_type = "application/octet-stream"
        file_id = ""

        if message.document:
            doc = message.document
            file_name = doc.file_name or "file"
            file_size = doc.file_size or 0
            mime_type = doc.mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream"
            file_id = doc.file_id
        elif message.video:
            vid = message.video
            file_name = getattr(vid, "file_name", None) or f"video_{vid.file_unique_id}.mp4"
            file_size = vid.file_size or 0
            mime_type = vid.mime_type or "video/mp4"
            file_id = vid.file_id
        elif message.audio:
            aud = message.audio
            file_name = aud.file_name or f"audio_{aud.file_unique_id}.mp3"
            file_size = aud.file_size or 0
            mime_type = aud.mime_type or "audio/mpeg"
            file_id = aud.file_id
        elif message.animation:
            ani = message.animation
            file_name = getattr(ani, "file_name", None) or f"animation_{ani.file_unique_id}.mp4"
            file_size = ani.file_size or 0
            mime_type = ani.mime_type or "video/mp4"
            file_id = ani.file_id
        elif message.photo:
            photo = message.photo[-1] if isinstance(message.photo, (list, tuple)) else message.photo
            file_name = f"photo_{getattr(photo, 'file_unique_id', 'img')}.jpg"
            file_size = getattr(photo, "file_size", 0) or 0
            mime_type = "image/jpeg"
            file_id = getattr(photo, "file_id", "") or ""
        elif message.voice:
            voice = message.voice
            file_name = f"voice_{voice.file_unique_id}.ogg"
            file_size = voice.file_size or 0
            mime_type = voice.mime_type or "audio/ogg"
            file_id = voice.file_id
        elif message.video_note:
            vn = message.video_note
            file_name = f"videonote_{vn.file_unique_id}.mp4"
            file_size = vn.file_size or 0
            mime_type = "video/mp4"
            file_id = vn.file_id
        else:
            return await detecting_msg.edit_text(
                "❌ **Error:** Unsupported media type.\n\n"
                "Supported: documents, videos, audio, GIFs/animations, photos, voice notes, video notes."
            )

        if not file_id:
            return await detecting_msg.edit_text("❌ **Error:** Could not extract media details.")

        short_code = generate_short_code()
        file_meta = FileMetadata(
            file_id=file_id,
            file_unique_id=str(message.id),
            filename=file_name,
            mime_type=mime_type,
            file_size=file_size,
            uploader_id=user.id,
            short_code=short_code,
            chat_id=message.chat.id,
            message_id=message.id,
            expiry_time=None,
        )
        await files_col.insert_one(file_meta.dict())

        log_cf = _extract_tunnel_url_from_logs()
        if log_cf:
            await apply_auto_cloudflare_url(log_cf, source="media-upload-check")

        # Prefer Vercel website for Watch Online; tunnel still used as fallback
        media_base = await get_active_cloudflare_url()
        watch_base = (await get_admin_base_url()) or (await get_watch_page_base_url())
        if watch_base or media_base:
            base_url = watch_base or media_base
            links_ready = True
        else:
            try:
                base_url = normalize_public_base_url(settings.BASE_URL or settings.WEBSITE_URL or "")
                links_ready = True
            except ValueError as exc:
                logger.warning("Public BASE_URL not configured: %s", exc)
                base_url = None
                links_ready = False

        formatted_size = format_bytes(file_size) if file_size else "N/A"
        safe_name = html.escape(file_name)
        safe_mime = html.escape(mime_type)

        if links_ready:
            # When downloads are disabled, replace /dl/ with FileStore deep link if configured
            fs_username = (runtime_cfg.get("filestore_bot_username") or "").strip().lstrip("@")
            if downloads_enabled:
                download_url = f"{base_url}/dl/{short_code}"
            elif fs_username:
                download_url = f"https://t.me/{fs_username}?start=file_{short_code}"
            else:
                download_url = None
            stream_url = f"{base_url}/watch/{short_code}" if streaming_enabled else None
            active_links = []
            button_rows = []
            if download_url:
                if downloads_enabled:
                    label = "⚡ Direct Download"
                    link_text = "Direct Download"
                else:
                    label = "📥 Get File in Bot"
                    link_text = "Get File in Bot"
                active_links.append(f"📥 <a href=\"{html.escape(download_url, quote=True)}\">{link_text}</a>" if not downloads_enabled else f"⚡ <a href=\"{html.escape(download_url, quote=True)}\">{link_text}</a>")
                button_rows.append(build_button(label, url=download_url))
            if streaming_enabled:
                active_links.append(f"🍿 <a href=\"{html.escape(stream_url, quote=True)}\">Watch Online</a>")
                button_rows.append(build_button("🍿 Watch Online", url=stream_url))
            caption = (
                "💎 <b>Media Links Generated</b>\n\n"
                f"📂 <b>File Name:</b> <code>{safe_name}</code>\n"
                f"📦 <b>File Size:</b> <code>{html.escape(formatted_size)}</code>\n"
                f"⚙️ <b>MIME Type:</b> <code>{safe_mime}</code>\n\n"
                "🚀 <b>Available Links</b>\n" + "\n".join(active_links) + "\n\n"
                f"📢 <a href=\"{html.escape(settings.UPDATE_CHANNEL_URL, quote=True)}\">Updates Channel</a>"
            )
            user_buttons = _kb([button_rows, [build_button("📢 Updates Channel", url=settings.UPDATE_CHANNEL_URL)], [build_button("🗑️ Delete Link", callback_data=f"del_{short_code}")]])
            channel_buttons = _kb([button_rows, [build_button("📢 Updates Channel", url=settings.UPDATE_CHANNEL_URL)]])
        else:
            caption = (
                "💎 <b>File Received Successfully</b>\n\n"
                f"📂 <b>File Name:</b> <code>{safe_name}</code>\n"
                f"📦 <b>File Size:</b> <code>{html.escape(formatted_size)}</code>\n"
                f"⚙️ <b>MIME Type:</b> <code>{safe_mime}</code>\n\n"
                "⚠️ <b>Public links are initializing...</b>\n"
                "The ngrok tunnel URL is being auto-detected. Try again in a few seconds or use `/baseurl https://your-domain.ngrok-free.app`.\n\n"
                f"📢 <a href=\"{html.escape(settings.UPDATE_CHANNEL_URL, quote=True)}\">Updates Channel</a>"
            )
            user_buttons = _kb([[build_button("📢 Updates Channel", url=settings.UPDATE_CHANNEL_URL)], [build_button("🗑️ Delete Link", callback_data=f"del_{short_code}")]])
            channel_buttons = _kb([[build_button("📢 Updates Channel", url=settings.UPDATE_CHANNEL_URL)]])

        try:
            await detecting_msg.delete()
        except Exception:
            pass

        if settings.CHANNEL_ID and settings.CHANNEL_ID != message.chat.id:
            try:
                log_msg = await message.copy(
                    chat_id=settings.CHANNEL_ID,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=channel_buttons,
                )
                if log_msg and getattr(log_msg, "id", None):
                    await files_col.update_one(
                        {"short_code": short_code},
                        {"$set": {"storage_chat_id": settings.CHANNEL_ID, "storage_message_id": log_msg.id}},
                    )
            except Exception as e:
                logger.exception("Error mirroring to log channel: %s", e)

        try:
            await message.copy(
                chat_id=message.chat.id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=user_buttons,
            )
        except Exception as e:
            logger.exception("Error sending file with buttons: %s", e)
            try:
                await message.reply(caption, parse_mode=ParseMode.HTML, reply_markup=user_buttons)
            except Exception as e2:
                logger.exception("Fallback reply failed: %s", e2)


    @bot.on_message(filters.text & filters.private & ~filters.regex(r"^/"))
    async def telegram_message_link_handler(client, message: Message, raw_override: str | None = None):
        """Create links for media already hosted in a Telegram message; never mirror it to storage."""
        user = message.from_user
        if not user or user.is_bot:
            return
        # Single owner of filters.text & filters.private & ~^/: check every pending
        # admin text-input state here, in order, before falling through to t.me link
        # parsing. Two handlers registered on the same (overlapping) filter would mean
        # only the first ever fires — see _maybe_handle_bot_token_input's docstring.
        # Check /miniapp pending setup BEFORE _maybe_handle_bot_token_input so Mini App bot tokens aren't stolen by /addbots
        if raw_override is None and user.id in _awaiting_miniapp and _is_admin_user(user.id):
            await _handle_miniapp_text_input(client, message, user)
            return
        if raw_override is None and await handle_autobot_token_input(message, user, _is_admin_user):
            return
        if raw_override is None and await _maybe_handle_bot_token_input(client, message, user):
            return
        if raw_override is None and await _maybe_handle_proxy_input(client, message, user):
            return
        if raw_override is None and user.id in _awaiting_panel_session and _is_admin_user(user.id):
            await _handle_panel_session_text_input(client, message, user)
            return
        if raw_override is None and user.id in _awaiting_fspanel and _is_admin_user(user.id):
            await _handle_fspanel_text_input(client, message, user)
            return
        if raw_override is None and user.id in _awaiting_languages and _is_admin_user(user.id):
            await _handle_languages_text_input(client, message, user)
            return
        if raw_override is None and user.id in _awaiting_autoupdate and _is_admin_user(user.id):
            await _handle_autoupdate_text_input(client, message, user)
            return
        if raw_override is None and user.id in _awaiting_button and _is_admin_user(user.id):
            await _handle_button_text_input(client, message, user)
            return
        raw = (raw_override if raw_override is not None else (message.text or "")).strip()
        pending = _awaiting_shortener.get(user.id) if raw_override is None else None
        if pending and _is_admin_user(user.id):
            if raw.lower() in ("/cancel", "cancel"):
                _awaiting_shortener.pop(user.id, None)
                _shortener_draft.pop(user.id, None)
                return await message.reply("❌ Shortener setup cancelled.")
            if pending == "url":
                if not raw.startswith(("http://", "https://")):
                    return await message.reply("Send a valid http:// or https:// API URL (or /cancel).")
                _awaiting_shortener[user.id] = "api"
                _shortener_draft[user.id] = {"url": raw.strip()}
                return await message.reply("Now send the shortener API key (or /cancel).")
            if pending == "api":
                draft = _shortener_draft.pop(user.id, {})
                if not draft:
                    _awaiting_shortener.pop(user.id, None)
                    return await message.reply("Setup expired. Run /shorteners and Add again.")
                if not raw.strip():
                    return await message.reply("API key cannot be empty. Send the API key (or /cancel).")
                cfg = await db.site_settings.find_one({"_id":"shortener_config"}) or {"_id":"shortener_config","shorteners":[],"enabled":False,"expiry_seconds":300}
                providers = list(cfg.get("shorteners") or [])
                providers.append({"url": draft["url"], "api_key": raw.strip()})
                await db.site_settings.update_one({"_id":"shortener_config"},{"$set":{"shorteners":providers}},upsert=True)
                _awaiting_shortener.pop(user.id, None)
                return await _show_shortener_settings(message)
            if pending == "expiry":
                m = re.fullmatch(r"\s*(\d+)\s*([smhdw]?)\s*", raw.lower())
                if not m:
                    return await message.reply("Invalid duration. Use 300s, 5m, 2h, 1d or 1w.")
                amount, unit = int(m.group(1)), m.group(2)
                seconds = amount * {"":1,"s":1,"m":60,"h":3600,"d":86400,"w":604800}[unit]
                if seconds < 1 or seconds > 31536000:
                    return await message.reply("Expiry must be between 1 second and 365 days.")
                await db.site_settings.update_one({"_id":"shortener_config"},{"$set":{"expiry_seconds":seconds}},upsert=True)
                _awaiting_shortener.pop(user.id, None)
                return await _show_shortener_settings(message)

        # /mixbatch custom part names input (collect multiple messages until /done)
        if raw_override is None and user.id in _awaiting_mixbatch and _is_admin_user(user.id):
            if raw.lower() in ("/cancel", "cancel"):
                _awaiting_mixbatch.pop(user.id, None)
                return await message.reply("❌ MixBatch session cancelled.")
            st = _awaiting_mixbatch.get(user.id) or {}
            lines = _parse_mixbatch_names(raw)
            if not lines:
                return await message.reply(
                    "⚠️ Send at least one part name (e.g. `1. Part 1`, `2. Part 2`), "
                    "`/done` to finish, `/skip` to use default names, or `/cancel` to abort."
                )
            st.setdefault("names", []).extend(lines)
            total_files = len(st.get("prepared") or [])
            cur_cnt = len(st["names"])
            return await message.reply(
                f"✅ Added <b>{len(lines)}</b> name(s) — total <code>{cur_cnt}/{total_files}</code>.\n"
                "Send more names or send <b>/done</b> to generate the MixBatch watch link.",
                parse_mode=ParseMode.HTML,
            )

        # /addgroups text input (collect multiple messages until /done)
        if raw_override is None and user.id in _awaiting_addgroups and _is_admin_user(user.id):
            return await _ingest_addgroups_text(message, user.id, raw)

        match = re.search(r"https?://(?:t|telegram)\.(?:me|dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]+)/(?:\d+/)?(\d+))(?:\?.*)?$", raw)
        if not match:
            # Admin sent a direct HTTP(S) download link -> check if alive, then return watch link
            url_m = re.search(r'(https?://[^\s<>"]+)', raw)
            if url_m and _is_admin_user(user.id) and "/title/" not in url_m.group(1):
                dl_url = url_m.group(1).rstrip(".,;)")
                status = await message.reply("🔎 Checking download link status…")
                try:
                    base_url = (
                        (await get_watch_page_base_url())
                        or (await get_active_cloudflare_url())
                        or (await get_active_website_url())
                        or settings.BASE_URL
                        or settings.WEBSITE_URL
                    )
                    base_url = str(base_url or "").rstrip("/")
                    if not base_url:
                        return await status.edit_text("❌ No public website URL configured for watch links.")

                    # Case R: Replace existing watch link's download URL in place
                    # Format: Original watch link | download link
                    if "|" in raw:
                        _parts = [p.strip() for p in raw.split("|", 1)]
                        _left_u = _parts[0]
                        _right_u = _parts[1].rstrip(".,;)")
                        _rep_m = re.search(r"/(?:watch|dl|stream)/([A-Za-z0-9_-]{3,64})(?:[/?#]|$)", _left_u, re.I)
                        _new_url_m = re.search(r'(https?://[^\s<>"]+)', _right_u)
                        if _rep_m and _new_url_m:
                            sc = _rep_m.group(1)
                            new_dl = _new_url_m.group(1).rstrip(".,;)")
                            existing = await files_col.find_one({"short_code": sc})
                            if not existing:
                                return await status.edit_text(
                                    f"❌ <b>Existing watch link not found:</b> <code>{html.escape(sc)}</code>",
                                    parse_mode=ParseMode.HTML,
                                )
                            import urllib.parse as _up
                            from app.utils.gofile import is_gofile_url as _is_gf, resolve_gofile_link as _res_gf
                            if _is_gf(new_dl):
                                gf = await _res_gf(new_dl, db=db)
                                if not gf.get("ok"):
                                    return await status.edit_text(
                                        f"❌ <b>New GoFile download link is invalid</b>\n"
                                        f"Reason: <code>{html.escape(str(gf.get('error') or 'Unknown'))}</code>",
                                        parse_mode=ParseMode.HTML,
                                    )
                                item = (gf.get("files") or [{}])[0]
                                direct_url = str(item.get("direct_url") or "")
                                fname = str(item.get("name") or existing.get("filename") or "video.mp4")
                                fsize = int(item.get("size") or existing.get("file_size") or 0)
                                fmime = str(item.get("mime_type") or mimetypes.guess_type(fname)[0] or "video/mp4")
                                await files_col.update_one(
                                    {"_id": existing["_id"]},
                                    {"$set": {
                                        "external_url": direct_url,
                                        "external_headers": gf.get("headers") or {},
                                        "source_type": "gofile",
                                        "gofile_content_id": str(gf.get("content_id") or ""),
                                        "gofile_file_id": str(item.get("id") or ""),
                                        "gofile_share_url": str(gf.get("share_url") or new_dl),
                                        "filename": fname,
                                        "mime_type": fmime,
                                        "file_size": fsize,
                                        "updated_at": datetime.datetime.utcnow(),
                                    }},
                                )
                                try:
                                    from app.main import _FILE_META_CACHE as _FMC
                                    _FMC.pop(sc, None)
                                except Exception:
                                    pass
                                watch_url = f"{base_url}/watch/{sc}"
                                return await status.edit_text(
                                    f"✅ <b>Existing Watch Link Updated (GoFile)!</b>\n\n"
                                    f"▶️ <b>Same Watch Link:</b> <code>{html.escape(watch_url)}</code>\n"
                                    f"📁 File: <code>{html.escape(fname)}</code>\n"
                                    f"📦 Size: <code>{format_bytes(fsize) if fsize else 'Unknown'}</code>\n"
                                    f"⬇️ <b>New Download Link:</b> <code>{html.escape(direct_url)}</code>\n\n"
                                    f"<i>No new watch link created — existing page buttons automatically use this new link.</i>",
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True,
                                )
                            # Direct HTTP(S) download link replacement (multi-strategy probe + save working headers)
                            _browser_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                            _ep = _up.urlparse(new_dl)
                            _orig = f"{_ep.scheme}://{_ep.netloc}" if (_ep.scheme and _ep.netloc) else ""
                            _probe_candidates = [{"User-Agent": _browser_ua, "Accept": "*/*", "Accept-Encoding": "identity"}]
                            if (_ep.hostname or "").lower().endswith("gofile.io"):
                                try:
                                    from app.utils.gofile import get_gofile_download_headers as _gf_dl_h
                                    _gfh = await _gf_dl_h(db=db)
                                    if _gfh.get("Cookie"):
                                        _probe_candidates.insert(0, {**_probe_candidates[0], **_gfh})
                                except Exception:
                                    pass
                            if _orig:
                                _probe_candidates.append({"User-Agent": _browser_ua, "Accept": "*/*", "Accept-Encoding": "identity", "Referer": _orig + "/", "Origin": _orig})
                            _probe_candidates.append({"User-Agent": "Lavf/60.16.100", "Accept": "*/*", "Accept-Encoding": "identity"})
                            st_code, hdrs, _saved_hdrs = 0, {}, {}
                            _rate_limited = False
                            async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as hc:
                                for _cand in _probe_candidates:
                                    resp = await hc.head(new_dl, headers=_cand)
                                    if resp.status_code == 429:
                                        _ra_raw = str(resp.headers.get("retry-after") or "").strip()
                                        try:
                                            _ra_sec = min(max(float(_ra_raw), 0.6), 2.5)
                                        except Exception:
                                            _ra_sec = 1.2
                                        await asyncio.sleep(_ra_sec)
                                        async with hc.stream("GET", new_dl, headers={**_cand, "Range": "bytes=0-0"}) as gresp:
                                            st_code = gresp.status_code
                                            hdrs = dict(gresp.headers)
                                        if st_code == 429:
                                            _rate_limited = True
                                            _saved_hdrs = {k: v for k, v in _cand.items() if k.lower() in ("user-agent", "referer", "origin", "cookie")}
                                            break
                                    elif resp.status_code in (400, 401, 403, 405, 406, 501) or (resp.status_code < 400 and not resp.headers.get("content-length") and not str(resp.headers.get("content-type") or "").lower().startswith(("video/", "audio/", "application/octet-stream"))):
                                        async with hc.stream("GET", new_dl, headers={**_cand, "Range": "bytes=0-0"}) as gresp:
                                            st_code = gresp.status_code
                                            hdrs = dict(gresp.headers)
                                        if st_code == 429:
                                            _rate_limited = True
                                            _saved_hdrs = {k: v for k, v in _cand.items() if k.lower() in ("user-agent", "referer", "origin", "cookie")}
                                            break
                                    else:
                                        st_code = resp.status_code
                                        hdrs = dict(resp.headers)
                                    _ct_chk = str(hdrs.get("content-type") or "").split(";")[0].strip().lower()
                                    if st_code < 400 and not _ct_chk.startswith("text/html"):
                                        _saved_hdrs = {k: v for k, v in _cand.items() if k.lower() in ("user-agent", "referer", "origin", "cookie")}
                                        break
                            ctype = str(hdrs.get("content-type") or "").split(";")[0].strip().lower()
                            if not _rate_limited and (st_code >= 400 or ctype.startswith("text/html")):
                                reason = f"HTTP {st_code}" if st_code >= 400 else "URL returned an HTML page instead of a media file"
                                return await status.edit_text(
                                    f"❌ <b>Replacement download link is dead / invalid</b> ({reason}).\nExisting watch link was NOT changed."
                                )
                            if _rate_limited and ctype.startswith("text/html"):
                                ctype = ""
                            cd = hdrs.get("content-disposition") or ""
                            fn_m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.I)
                            fname = _up.unquote(fn_m.group(1).strip()) if fn_m else (_up.unquote(_up.urlparse(new_dl).path.rstrip("/").split("/")[-1]) or existing.get("filename") or "video.mp4")
                            mime = (ctype if ctype and ctype != "application/octet-stream" else None) or mimetypes.guess_type(fname)[0] or "video/mp4"
                            cr = hdrs.get("content-range") or ""
                            cr_m = re.search(r"/(\d+)$", cr)
                            fsize = int(cr_m.group(1)) if cr_m else int(hdrs.get("content-length") or existing.get("file_size") or 0)
                            _set_fields = {
                                "external_url": new_dl,
                                "source_type": "external",
                                "filename": fname,
                                "mime_type": mime,
                                "file_size": fsize,
                                "updated_at": datetime.datetime.utcnow(),
                            }
                            _unset_fields = {"gofile_content_id": "", "gofile_file_id": "", "gofile_share_url": ""}
                            if _saved_hdrs:
                                _set_fields["external_headers"] = _saved_hdrs
                            else:
                                _unset_fields["external_headers"] = ""
                            await files_col.update_one(
                                {"_id": existing["_id"]},
                                {"$set": _set_fields, "$unset": _unset_fields},
                            )
                            try:
                                from app.main import _FILE_META_CACHE as _FMC
                                _FMC.pop(sc, None)
                            except Exception:
                                pass
                            watch_url = f"{base_url}/watch/{sc}"
                            return await status.edit_text(
                                f"✅ <b>Existing Watch Link Updated!</b>\n\n"
                                f"▶️ <b>Same Watch Link:</b> <code>{html.escape(watch_url)}</code>\n"
                                f"📁 File: <code>{html.escape(fname)}</code>\n"
                                f"📦 Size: <code>{format_bytes(fsize) if fsize else 'Unknown'}</code>\n"
                                f"⬇️ <b>New Download Link:</b> <code>{html.escape(new_dl)}</code>\n\n"
                                f"<i>No new watch link created — existing page buttons automatically use this new link.</i>",
                                parse_mode=ParseMode.HTML,
                                disable_web_page_preview=True,
                            )

                    # Case 0: GoFile share link (e.g. https://gofile.io/d/KaIcv8vA)
                    from app.utils.gofile import is_gofile_url, resolve_gofile_link
                    if is_gofile_url(dl_url):
                        gf = await resolve_gofile_link(dl_url, db=db)
                        if not gf.get("ok"):
                            return await status.edit_text(
                                f"❌ <b>GoFile link is invalid / unreachable</b>\n"
                                f"Reason: <code>{html.escape(str(gf.get('error') or 'Unknown error'))}</code>\n"
                                f"Watch link cannot be created.",
                                parse_mode=ParseMode.HTML,
                            )
                        gf_files = gf.get("files") or []
                        gf_headers = gf.get("headers") or {}
                        gf_cid = str(gf.get("content_id") or "")
                        gf_share = str(gf.get("share_url") or dl_url)
                        lines = [f"✅ <b>GoFile link is valid!</b> ({len(gf_files)} file(s) found)\n"]
                        for idx, item in enumerate(gf_files[:10], start=1):
                            fname = str(item.get("name") or "video.mp4")
                            fsize = int(item.get("size") or 0)
                            fmime = str(item.get("mime_type") or mimetypes.guess_type(fname)[0] or "video/mp4")
                            direct_url = str(item.get("direct_url") or "")
                            gf_fid = str(item.get("id") or f"f{idx}")
                            existing = await files_col.find_one({"source_type": "gofile", "gofile_content_id": gf_cid, "gofile_file_id": gf_fid})
                            if not existing:
                                existing = await files_col.find_one({"external_url": direct_url})
                            if existing and existing.get("short_code"):
                                sc = existing["short_code"]
                                await files_col.update_one(
                                    {"_id": existing["_id"]},
                                    {"$set": {
                                        "filename": fname,
                                        "mime_type": fmime,
                                        "file_size": fsize,
                                        "external_url": direct_url,
                                        "external_headers": gf_headers,
                                        "source_type": "gofile",
                                        "gofile_content_id": gf_cid,
                                        "gofile_file_id": gf_fid,
                                        "gofile_share_url": gf_share,
                                    }},
                                )
                            else:
                                sc = generate_short_code()
                                await files_col.insert_one({
                                    "file_id": f"gf_{sc}",
                                    "file_unique_id": f"gf_{gf_cid}_{gf_fid}",
                                    "filename": fname,
                                    "mime_type": fmime,
                                    "file_size": fsize,
                                    "uploader_id": user.id,
                                    "created_at": datetime.datetime.utcnow(),
                                    "expiry_time": None,
                                    "access_count": 0,
                                    "short_code": sc,
                                    "chat_id": 0,
                                    "message_id": 0,
                                    "external_url": direct_url,
                                    "external_headers": gf_headers,
                                    "source_type": "gofile",
                                    "gofile_content_id": gf_cid,
                                    "gofile_file_id": gf_fid,
                                    "gofile_share_url": gf_share,
                                })
                            try:
                                from app.main import _FILE_META_CACHE as _FMC
                                _FMC.pop(sc, None)
                            except Exception:
                                pass
                            watch_url = f"{base_url}/watch/{sc}"
                            size_str = format_bytes(fsize) if fsize else "Unknown"
                            if len(gf_files) > 1:
                                lines.append(f"<b>{idx}. {html.escape(fname)}</b> ({size_str})")
                            else:
                                lines.append(f"📁 File: <code>{html.escape(fname)}</code>\n📦 Size: <code>{size_str}</code>")
                            lines.append(f"▶️ <b>Watch Link:</b> <code>{html.escape(watch_url)}</code>")
                            lines.append(f"⬇️ <b>Download Link:</b> <code>{html.escape(direct_url)}</code>\n")
                        if len(gf_files) > 10:
                            lines.append(f"<i>…and {len(gf_files) - 10} more file(s) in this GoFile folder.</i>\n")
                        lines.append("<i>Note: GoFile direct tokens refresh automatically on playback if expired.</i>")
                        return await status.edit_text(
                            "\n".join(lines),
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )

                    # Normalize Pixeldrain share URLs (/u/<id>) to direct download URLs
                    _pd_bm = re.match(r"^https?://(?:www\.)?pixeldrain\.com/u/([A-Za-z0-9_-]+)", dl_url, re.I)
                    if _pd_bm:
                        dl_url = f"https://pixeldrain.com/api/file/{_pd_bm.group(1)}?download"

                    # Case A: Own /dl/<short_code> or /stream/<short_code> link (never match /watch/ext)
                    own_m = re.search(r"/(?:dl|stream|watch)/([A-Za-z0-9_-]{3,64})(?:[/?#]|$)", dl_url, re.I)
                    if own_m and own_m.group(1).lower() != "ext":
                        sc = own_m.group(1)
                        rec = await files_col.find_one({"short_code": sc})
                        if not rec:
                            return await status.edit_text("❌ **Download link is dead** (file not found). Watch link is also dead.")
                        if rec.get("source_type") == "gofile" and rec.get("gofile_share_url"):
                            from app.utils.gofile import refresh_gofile_file_doc
                            rec, _ = await refresh_gofile_file_doc(rec, db=db, files_col=files_col)
                        ext = rec.get("external_url")
                        if ext:
                            async with httpx.AsyncClient(follow_redirects=True, timeout=12.0) as hc:
                                pr = await hc.head(ext)
                                if pr.status_code in (403, 405):
                                    pr = await hc.get(ext, headers={"Range": "bytes=0-0"})
                                if pr.status_code >= 400 and pr.status_code != 429:
                                    return await status.edit_text(
                                        f"❌ **Download link is dead** (HTTP `{pr.status_code}`).\nWatch link is also dead."
                                    )
                        try:
                            from app.main import _FILE_META_CACHE as _FMC
                            _FMC.pop(sc, None)
                        except Exception:
                            pass
                        watch_url = f"{base_url}/watch/{sc}"
                        return await status.edit_text(
                            f"✅ <b>Download link is working!</b>\n\n"
                            f"📁 File: <code>{html.escape(str(rec.get('filename') or 'Media'))}</code>\n"
                            f"▶️ <b>Watch Link:</b> <code>{html.escape(watch_url)}</code>",
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )

                    # Case B: External direct download URL (multi-strategy probe + save working headers)
                    import urllib.parse as _up
                    _browser_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    _ep = _up.urlparse(dl_url)
                    _orig = f"{_ep.scheme}://{_ep.netloc}" if (_ep.scheme and _ep.netloc) else ""
                    _probe_candidates = [{"User-Agent": _browser_ua, "Accept": "*/*", "Accept-Encoding": "identity"}]
                    if (_ep.hostname or "").lower().endswith("gofile.io"):
                        try:
                            from app.utils.gofile import get_gofile_download_headers as _gf_dl_h
                            _gfh = await _gf_dl_h(db=db)
                            if _gfh.get("Cookie"):
                                _probe_candidates.insert(0, {**_probe_candidates[0], **_gfh})
                        except Exception:
                            pass
                    if _orig:
                        _probe_candidates.append({"User-Agent": _browser_ua, "Accept": "*/*", "Accept-Encoding": "identity", "Referer": _orig + "/", "Origin": _orig})
                    _probe_candidates.append({"User-Agent": "Lavf/60.16.100", "Accept": "*/*", "Accept-Encoding": "identity"})
                    st_code, hdrs, _saved_hdrs = 0, {}, {}
                    _rate_limited = False
                    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as hc:
                        for _cand in _probe_candidates:
                            resp = await hc.head(dl_url, headers=_cand)
                            if resp.status_code == 429:
                                _ra_raw = str(resp.headers.get("retry-after") or "").strip()
                                try:
                                    _ra_sec = min(max(float(_ra_raw), 0.6), 2.5)
                                except Exception:
                                    _ra_sec = 1.2
                                await asyncio.sleep(_ra_sec)
                                async with hc.stream("GET", dl_url, headers={**_cand, "Range": "bytes=0-0"}) as gresp:
                                    st_code = gresp.status_code
                                    hdrs = dict(gresp.headers)
                                if st_code == 429:
                                    _rate_limited = True
                                    _saved_hdrs = {k: v for k, v in _cand.items() if k.lower() in ("user-agent", "referer", "origin", "cookie")}
                                    break
                            elif resp.status_code in (400, 401, 403, 405, 406, 501) or (resp.status_code < 400 and not resp.headers.get("content-length") and not str(resp.headers.get("content-type") or "").lower().startswith(("video/", "audio/", "application/octet-stream"))):
                                async with hc.stream("GET", dl_url, headers={**_cand, "Range": "bytes=0-0"}) as gresp:
                                    st_code = gresp.status_code
                                    hdrs = dict(gresp.headers)
                                if st_code == 429:
                                    _rate_limited = True
                                    _saved_hdrs = {k: v for k, v in _cand.items() if k.lower() in ("user-agent", "referer", "origin", "cookie")}
                                    break
                            else:
                                st_code = resp.status_code
                                hdrs = dict(resp.headers)
                            _ct_chk = str(hdrs.get("content-type") or "").split(";")[0].strip().lower()
                            if st_code < 400 and not _ct_chk.startswith("text/html"):
                                _saved_hdrs = {k: v for k, v in _cand.items() if k.lower() in ("user-agent", "referer", "origin", "cookie")}
                                break

                    ctype = str(hdrs.get("content-type") or "").split(";")[0].strip().lower()
                    if not _rate_limited and (st_code >= 400 or ctype.startswith("text/html")):
                        reason = f"HTTP {st_code}" if st_code >= 400 else "URL returned an HTML page instead of a media file"
                        return await status.edit_text(
                            f"❌ **Download link is dead / invalid** ({reason}).\nWatch link cannot be created."
                        )
                    if _rate_limited and ctype.startswith("text/html"):
                        ctype = ""

                    cd = hdrs.get("content-disposition") or ""
                    fn_m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.I)
                    if fn_m:
                        fname = _up.unquote(fn_m.group(1).strip())
                    else:
                        path_part = _up.unquote(_up.urlparse(dl_url).path.rstrip("/").split("/")[-1])
                        fname = path_part or "video.mp4"
                    mime = (ctype if ctype and ctype != "application/octet-stream" else None) or mimetypes.guess_type(fname)[0] or "video/mp4"
                    cr = hdrs.get("content-range") or ""
                    cr_m = re.search(r"/(\d+)$", cr)
                    fsize = int(cr_m.group(1)) if cr_m else int(hdrs.get("content-length") or 0)

                    existing = await files_col.find_one({"external_url": dl_url})
                    if existing and existing.get("short_code"):
                        sc = existing["short_code"]
                        _upd = {"filename": fname, "mime_type": mime, "file_size": fsize}
                        if _saved_hdrs:
                            _upd["external_headers"] = _saved_hdrs
                        await files_col.update_one(
                            {"_id": existing["_id"]},
                            {"$set": _upd},
                        )
                    else:
                        sc = generate_short_code()
                        _new_doc = {
                            "file_id": f"ext_{sc}",
                            "file_unique_id": f"ext_{sc}",
                            "filename": fname,
                            "mime_type": mime,
                            "file_size": fsize,
                            "uploader_id": user.id,
                            "created_at": datetime.datetime.utcnow(),
                            "expiry_time": None,
                            "access_count": 0,
                            "short_code": sc,
                            "chat_id": 0,
                            "message_id": 0,
                            "external_url": dl_url,
                            "source_type": "external",
                        }
                        if _saved_hdrs:
                            _new_doc["external_headers"] = _saved_hdrs
                        await files_col.insert_one(_new_doc)
                    try:
                        from app.main import _FILE_META_CACHE as _FMC
                        _FMC.pop(sc, None)
                    except Exception:
                        pass
                    watch_url = f"{base_url}/watch/{sc}"
                    size_str = format_bytes(fsize) if fsize else "Unknown"
                    return await status.edit_text(
                        f"✅ <b>Download link is working!</b>\n\n"
                        f"📁 File: <code>{html.escape(fname)}</code>\n"
                        f"📦 Size: <code>{size_str}</code>\n"
                        f"▶️ <b>Watch Link:</b> <code>{html.escape(watch_url)}</code>\n\n"
                        f"<i>Note: Watch link stays synced — if the download link dies, watch will also stop working.</i>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except Exception as exc:
                    return await status.edit_text(
                        f"❌ **Download link is dead / unreachable** (`{type(exc).__name__}`).\nWatch link is also dead."
                    )
            return
        if not _is_admin_user(user.id) and not await is_access_allowed(user.id):
            return await message.reply("🔒 This bot is restricted by the administrator.")
        user_data = await users_col.find_one({"user_id": user.id})
        if user_data and user_data.get("is_banned"):
            return await message.reply("🚫 Your account has been suspended.")
        if not _is_admin_user(user.id) and not await check_rate_limit(user.id):
            return await message.reply("⏳ Please wait a few seconds before requesting another link.")
        if not _is_admin_user(user.id):
            _fsub_ok, invite_rows, body = await check_fsub_status(client, user.id)
        else:
            _fsub_ok, invite_rows, body = True, [], ""
        if not _fsub_ok:
            return await message.reply(
                body,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )
        runtime_cfg = await db.site_settings.find_one({"_id": "runtime"}) or {}
        downloads_enabled = runtime_cfg.get("downloads_enabled", True)
        streaming_enabled = runtime_cfg.get("streaming_enabled", True)
        fs_configured = bool((runtime_cfg.get("filestore_bot_username") or "").strip())
        if _is_admin_user(user.id):
            downloads_enabled = streaming_enabled = True
        if not downloads_enabled and not streaming_enabled and not fs_configured:
            return await message.reply("🚫 Downloads and streaming are currently disabled.")
        status = await message.reply("🔎 Checking Telegram message access…")
        try:
            if match.group(1):
                chat_ref = int("-100" + match.group(1))
                msg_id = int(match.group(2))
            else:
                chat_ref = "@" + match.group(3)
                msg_id = int(match.group(4))
            source_msg = await _fetch_message_with_fallback(client, chat_ref, msg_id)
            if not source_msg or not _is_media_message(source_msg):
                return await status.edit_text(
                    "❌ **No accessible media found.**\n\n"
                    "The message may be deleted, unsupported, or the bot may not have permission to view that channel."
                )

            media = (source_msg.document or source_msg.video or source_msg.audio or
                     source_msg.animation or source_msg.photo or source_msg.voice or
                     source_msg.video_note)
            if source_msg.document:
                file_name = media.file_name or "file"
                mime_type = media.mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream"
                if file_name.lower().strip().endswith(".txt") or mime_type.lower().strip() == "text/plain":
                    return await status.edit_text("🚫 **`.txt` files cannot be used to generate stream or download links.**")
            elif source_msg.video:
                file_name = getattr(media, "file_name", None) or f"video_{media.file_unique_id}.mp4"
                mime_type = media.mime_type or "video/mp4"
            elif source_msg.audio:
                file_name = media.file_name or f"audio_{media.file_unique_id}.mp3"
                mime_type = media.mime_type or "audio/mpeg"
            elif source_msg.animation:
                file_name = getattr(media, "file_name", None) or f"animation_{media.file_unique_id}.mp4"
                mime_type = media.mime_type or "video/mp4"
            elif source_msg.photo:
                media = source_msg.photo[-1] if isinstance(source_msg.photo, (list, tuple)) else source_msg.photo
                file_name, mime_type = f"photo_{media.file_unique_id}.jpg", "image/jpeg"
            elif source_msg.voice:
                file_name, mime_type = f"voice_{media.file_unique_id}.ogg", media.mime_type or "audio/ogg"
            else:
                file_name, mime_type = f"video_note_{media.file_unique_id}.mp4", "video/mp4"

            file_id = getattr(media, "file_id", None)
            if not file_id:
                return await status.edit_text("❌ Telegram did not provide a downloadable file reference.")
            existing = await files_col.find_one({
                "chat_id": source_msg.chat.id,
                "message_id": source_msg.id,
                "file_id": file_id,
            })
            if existing:
                short_code = existing["short_code"]
            else:
                short_code = generate_short_code()
                file_meta = FileMetadata(
                    file_id=file_id,
                    file_unique_id=str(getattr(media, "file_unique_id", source_msg.id)),
                    filename=file_name,
                    mime_type=mime_type,
                    file_size=getattr(media, "file_size", 0) or 0,
                    uploader_id=user.id,
                    short_code=short_code,
                    chat_id=source_msg.chat.id,
                    message_id=source_msg.id,
                    expiry_time=None,
                    storage_chat_id=None,
                    storage_message_id=None,
                )
                await files_col.insert_one(file_meta.dict())

            log_cf = _extract_tunnel_url_from_logs()
            if log_cf:
                await apply_auto_cloudflare_url(log_cf, source="telegram-message-link")
            base_url = await get_watch_page_base_url()
            if not base_url:
                base_url = await get_active_cloudflare_url()
            if not base_url:
                try:
                    base_url = normalize_public_base_url(settings.BASE_URL or settings.WEBSITE_URL or "")
                except ValueError:
                    base_url = None
            if not base_url:
                return await status.edit_text("⚠️ Media access is confirmed, but the public link host is not configured yet. Set /baseurl and try again.")

            links, buttons = [], []
            fs_username = (runtime_cfg.get("filestore_bot_username") or "").strip().lstrip("@")
            if downloads_enabled:
                dl = f"{base_url}/dl/{short_code}"
                links.append(f'⬇️ <a href="{html.escape(dl, quote=True)}">Direct Download</a>')
                buttons.append(build_button("⬇️ Download", url=dl))
            elif fs_username:
                dl = f"https://t.me/{fs_username}?start=file_{short_code}"
                links.append(f'📥 <a href="{html.escape(dl, quote=True)}">Get File in Bot</a>')
                buttons.append(build_button("📥 Get File in Bot", url=dl))
            if streaming_enabled:
                watch = f"{base_url}/watch/{short_code}"
                links.append(f'▶️ <a href="{html.escape(watch, quote=True)}">Watch / Stream</a>')
                buttons.append(build_button("▶️ Watch Online", url=watch))
            size = format_bytes(getattr(media, "file_size", 0) or 0)
            caption = (
                "✅ <b>Telegram message verified</b>\n\n"
                f"📁 <b>File:</b> <code>{html.escape(file_name)}</code>\n"
                f"📦 <b>Size:</b> <code>{html.escape(size)}</code>\n\n"
                "🔗 <b>Generated links</b>\n" + "\n".join(links) +
                "\n\n<i>Source: original Telegram message. No storage-channel copy was created.</i>"
            )
            await status.edit_text(caption, parse_mode=ParseMode.HTML,
                reply_markup=_kb([buttons]) if buttons else None,
                disable_web_page_preview=True)
        except Exception as exc:
            logger.info("Telegram source link could not be accessed for user %s: %s", user.id, exc)
            reason = str(exc).lower()
            if any(term in reason for term in ("peer_id_invalid", "peer id invalid", "id not found", "chat not found", "channel_private", "user_not_participant", "private")):
                detail = "The bot cannot access this private channel/chat. Ensure the primary bot is added as an admin/member of the channel, then try again."
            else:
                detail = (
                    "Telegram could not return that message to this bot. "
                    f"({html.escape(type(exc).__name__)}: {html.escape(str(exc)[:140])})"
                )
            try:
                await status.edit_text("❌ **Unable to access the Telegram message.**\n\n" + detail)
            except Exception:
                pass


    @bot.on_callback_query(filters.regex(r"^del_"))
    async def delete_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or user.is_bot:
            return
        _fsub_ok, _fsub_rows, _fsub_body = await check_fsub_status(client, user.id)
        if not _fsub_ok:
            _alert_txt = "⛔ You are banned from a required channel. Access is blocked." if is_banned_fsub_result(_fsub_body, _fsub_rows) else "🔒 Join the required channel(s) first, then try again."
            return await callback.answer(_alert_txt, show_alert=True)

        short_code = callback.data.split("_", 1)[1]
        file_data = await files_col.find_one({"short_code": short_code})
        if file_data and file_data["uploader_id"] == user.id:
            await files_col.delete_one({"short_code": short_code})
            await callback.message.edit_text("🗑️ **Link deleted successfully!**")
        else:
            await callback.answer("🚫 You are not authorized to delete this link.", show_alert=True)

    @bot.on_message(filters.command("search"))
    async def cms_search_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")

        raw = (message.text or "").strip()
        parts = raw.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            return await message.reply(
                "🔎 **TMDB Catalog Search**\n\n"
                "> `/search movie name` — search movies and series\n"
                "> `/search movie movie name` — movies only\n"
                "> `/search tv series name` — TV series only"
            )

        query_text = parts[1].strip()
        media_filter = "multi"
        typed = re.match(r"^(movie|movies|tv|series)\s*:\s*(.+)$", query_text, re.I)
        if typed:
            media_filter = "movie" if typed.group(1).lower() in ("movie", "movies") else "tv"
            query_text = typed.group(2).strip()
        else:
            typed = re.match(r"^(movie|movies|tv|series)\s+(.+)$", query_text, re.I)
            if typed:
                media_filter = "movie" if typed.group(1).lower() in ("movie", "movies") else "tv"
                query_text = typed.group(2).strip()

        if not query_text:
            return await message.reply("❌ Please provide a movie or series name.")
        rt_tmdb = (await db.site_settings.find_one({"_id": "runtime"}) or {}).get("tmdb_api_key", "")
        api_key = (getattr(settings, "TMDB_API_KEY", "") or os.getenv("TMDB_API_KEY", "") or rt_tmdb or "").strip()
        if not api_key:
            return await message.reply(
                "⚠️ **TMDB API key is not configured.**\n"
                "Add `TMDB_API_KEY` to the bot backend environment and restart the bot."
            )

        status = await message.reply(f"🔍 Searching TMDB for **{html.escape(query_text[:100])}**…")
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=8.0),
                headers={"Accept": "application/json"},
                follow_redirects=True,
            ) as http:
                response = await http.get(
                    f"https://api.themoviedb.org/3/search/{media_filter}",
                    params={"api_key": api_key, "query": query_text, "include_adult": "false", "language": "en-US", "page": 1},
                )
                response.raise_for_status()
                payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise ValueError("TMDB returned an unexpected response")

            rows = []
            saved = 0
            for item in payload["results"]:
                if not isinstance(item, dict):
                    continue
                media_type = item.get("media_type") if media_filter == "multi" else media_filter
                if media_type not in ("movie", "tv") or not item.get("id"):
                    continue
                title = (item.get("title") or item.get("name") or "").strip()
                if not title:
                    continue
                pending_id = secrets.token_hex(5)
                release_date = item.get("release_date") or item.get("first_air_date") or ""
                year = release_date[:4] if isinstance(release_date, str) and len(release_date) >= 4 else ""
                await db.cms_pending.insert_one({
                    "_id": pending_id,
                    "tmdb_id": int(item["id"]),
                    "media_type": media_type,
                    "title": title,
                    "overview": item.get("overview") or "",
                    "poster_path": item.get("poster_path") or "",
                    "backdrop_path": item.get("backdrop_path") or "",
                    "release_date": release_date,
                    "rating": item.get("vote_average"),
                    "created_at": datetime.datetime.utcnow(),
                })
                label = f"{title} ({year})" if year else title
                kind = "Movie" if media_type == "movie" else "TV"
                rows.append([build_button(f"{label[:42]} · {kind}", callback_data=f"cmscreate:{pending_id}")])
                saved += 1
                if saved >= 10:
                    break

            if not rows:
                return await status.edit_text(
                    f"🔎 No movie or TV results found for **{html.escape(query_text[:100])}**.\n"
                    "Try a different spelling or use `/search movie: name` / `/search tv: name`."
                )
            await status.edit_text(
                f"🎬 **TMDB Search Results**\n"
                f"> Query: `{html.escape(query_text[:100])}`\n"
                f"> Matches: `{len(rows)}`\n\n"
                "Select a result to publish its catalog page:",
                reply_markup=_kb(rows),
            )
        except httpx.HTTPStatusError as exc:
            logger.warning("TMDB search returned HTTP %s", exc.response.status_code)
            detail = ""
            try:
                detail = (exc.response.json() or {}).get("status_message", "")
            except Exception:
                pass
            await status.edit_text(
                f"❌ TMDB search failed (HTTP {exc.response.status_code}). "
                f"{html.escape(str(detail)[:250]) or 'Check the API key and TMDB availability.'}"
            )
        except (httpx.TimeoutException, httpx.RequestError):
            logger.exception("TMDB search network failure")
            await status.edit_text("⏳ TMDB did not respond. Please try `/search` again in a moment.")
        except Exception as exc:
            logger.exception("TMDB search failed")
            await status.edit_text(f"❌ TMDB search failed: `{type(exc).__name__}`")

    @bot.on_callback_query(filters.regex(r"^cmscreate:"))
    async def cms_create_callback(client, callback: CallbackQuery):
        try:
            user = callback.from_user
            if not user or not _is_admin_user(user.id):
                return await callback.answer("Admins only", show_alert=True)
            data = getattr(callback, "data", "") or ""
            pending_id = data.split(":", 1)[1] if ":" in data else ""
            pending = await db.cms_pending.find_one({"_id": pending_id}) if pending_id else None
            if not pending or pending.get("media_type") not in ("movie", "tv") or not pending.get("tmdb_id"):
                return await callback.answer("Search result expired. Run /search again.", show_alert=True)
            slug = re.sub(r"[^a-z0-9]+", "-", pending["title"].lower()).strip("-") or secrets.token_hex(5)
            base, n = slug, 2
            while await db.catalog_pages.find_one({"slug": slug}):
                slug = f"{base}-{n}"
                n += 1
            category = "web-series" if pending["media_type"] == "tv" else "movies"
            extra = {"genres": [], "imdb_id": "", "runtime": None, "tagline": "", "backdrop_path": pending.get("backdrop_path", "")}
            rt_tmdb = (await db.site_settings.find_one({"_id": "runtime"}) or {}).get("tmdb_api_key", "")
            tmdb_key = (getattr(settings, "TMDB_API_KEY", "") or os.getenv("TMDB_API_KEY", "") or rt_tmdb or "").strip()
            if tmdb_key:
                try:
                    endpoint = "tv" if pending["media_type"] == "tv" else "movie"
                    async with httpx.AsyncClient(timeout=15) as http:
                        detail = await http.get(
                            f"https://api.themoviedb.org/3/{endpoint}/{pending['tmdb_id']}",
                            params={
                                "api_key": tmdb_key,
                                "append_to_response": "external_ids,images",
                                "language": "en-US",
                                "include_image_language": "en,null",
                            },
                        )
                        detail.raise_for_status()
                        metadata = detail.json()
                    imgs = metadata.get("images") or {}
                    en_bd = next((x.get("file_path") for x in (imgs.get("backdrops") or []) if isinstance(x, dict) and x.get("file_path") and x.get("iso_639_1") == "en"), None)
                    en_ps = next((x.get("file_path") for x in (imgs.get("posters") or []) if isinstance(x, dict) and x.get("file_path") and x.get("iso_639_1") == "en"), None)
                    extra = {
                        "genres": [g.get("name", "") for g in metadata.get("genres", [])],
                        "imdb_id": (metadata.get("external_ids") or {}).get("imdb_id") or metadata.get("imdb_id", ""),
                        "runtime": metadata.get("runtime") or (metadata.get("episode_run_time") or [None])[0],
                        "tagline": metadata.get("tagline", ""),
                        "backdrop_path": en_bd or metadata.get("backdrop_path") or pending.get("backdrop_path", ""),
                        "poster_path": en_ps or metadata.get("poster_path") or pending.get("poster_path", ""),
                        "backdrop_lang_en": True,
                        "backdrop_lang_en_v2": True,
                    }
                except Exception:
                    logger.exception("TMDB details lookup failed; publishing search metadata only")
            new_page_doc = {
                "slug": slug,
                "title": pending["title"],
                "overview": pending.get("overview", ""),
                "poster_path": pending.get("poster_path", ""),
                "release_date": pending.get("release_date", ""),
                "rating": pending.get("rating"),
                "media_type": pending["media_type"],
                "category_slugs": [category],
                "groups": [],
                "published": True,
                "created_at": datetime.datetime.utcnow(),
                "updated_at": datetime.datetime.utcnow(),
                **extra,
            }
            await db.catalog_pages.insert_one(new_page_doc)
            await db.cms_pending.delete_one({"_id": pending_id})
            web_base = (
                (await get_watch_page_base_url())
                or (await get_active_website_url())
                or (getattr(settings, "BASE_URL", "") or "")
            ).rstrip("/")
            page_url = f"{web_base}/title/{slug}" if web_base else f"/title/{slug}"
            page_title = html.escape(str(pending.get("title") or slug))
            safe_page_url = html.escape(page_url, quote=True)
            try:
                await callback.answer("Published ✅")
            except Exception:
                pass
            btn_rows = []
            if page_url.startswith("http"):
                btn_rows.append([build_button("🌐 Open Page", url=page_url, style="primary")])
            await callback.message.edit_text(
                f'✅ Page created: <a href="{safe_page_url}">{page_title}</a>\n'
                "Use /edit or /addgroups while replying to this message, or open /panel to manage page groups and buttons.",
                reply_markup=_kb(btn_rows) if btn_rows else None,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.exception("cms_create_callback failed")
            try:
                await callback.answer(f"❌ Failed: {str(exc)[:180]}", show_alert=True)
            except Exception:
                pass

    @bot.on_callback_query(filters.regex(r"^cmscat:"))
    async def cms_category_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)
        pending_id = callback.data.split(":", 1)[1]
        pending = await db.cms_pending.find_one({"_id": pending_id, "action": "category"})
        if not pending:
            return await callback.answer("Selection expired", show_alert=True)
        await db.catalog_pages.update_one(
            {"slug": pending["page_slug"]},
            {"$addToSet": {"category_slugs": pending["category_slug"]}, "$set": {"updated_at": datetime.datetime.utcnow()}},
        )
        await db.cms_pending.delete_one({"_id": pending_id})
        await callback.message.edit_text("✅ Page category updated. The website catalog is updated automatically.")
        await callback.answer("Category assigned")

    @bot.on_message(filters.command(["username", "password"]))
    async def panel_credentials_handler(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        parts = (message.text or "").split(maxsplit=1)
        command = parts[0].split("@")[0].lower() if parts else ""
        if len(parts) < 2 or not parts[1].strip():
            usage = "/username your_new_username" if command == "/username" else "/password your_new_password"
            return await message.reply(f"Usage: `{usage}`")
        value = parts[1].strip()
        try:
            if command == "/username":
                if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", value):
                    return await message.reply("Username must be 3–64 characters and use only letters, numbers, dot, underscore or hyphen.")
                await settings_col.update_one({"key": "panel_username"}, {"$set": {"value": value, "updated_by": user.id, "updated_at": datetime.datetime.utcnow()}}, upsert=True)
                reply = f"✅ Panel username updated to `{value}`."
            else:
                if len(value) < 10 or len(value) > 256:
                    return await message.reply("Password must be 10–256 characters. Choose a strong, unique password.")
                salt, digest = make_password_hash(value)
                now = datetime.datetime.utcnow()
                await settings_col.update_one({"key": "panel_password_salt"}, {"$set": {"value": salt, "updated_by": user.id, "updated_at": now}}, upsert=True)
                await settings_col.update_one({"key": "panel_password_hash"}, {"$set": {"value": digest, "updated_by": user.id, "updated_at": now}}, upsert=True)
                reply = "✅ Panel password updated. The password is stored as a salted hash and will not be shown again."
        finally:
            try:
                await message.delete()
            except Exception:
                pass
        return await message.reply(reply + "\n\nOpen `/panel` and sign in with your configured credentials.")

    


    # ---------------- Upgraded /panel with Live Session String Speed Config ---------------- #
    async def _build_main_panel_home(base: str):
        current_cf = (await get_active_cloudflare_url()) or "Auto-detecting..."
        try:
            vercel_doc = await settings_col.find_one({"key": "vercel_url"}) or {}
            vercel_url = vercel_doc.get("value") or "Detected on first Vercel visit"
        except Exception:
            vercel_url = "—"
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        fs_user = (runtime.get("filestore_bot_username") or "").strip().lstrip("@") or "(not set)"
        st = session_manager.get_panel_session_status()
        if st.get("connected"):
            tier = "⭐ Telegram Premium (Full Speed)" if st.get("is_premium") else "Standard User Session"
            uname = f"@{st['username']}" if st.get("username") else st.get("name", "User")
            sess_line = f"{tier} · `{uname}` · DC{st.get('dc_id', '?')}"
        else:
            sess_line = "Not configured (using bot tokens only)"

        text = (
            "🔐 **HITLER YT · Control Panel**\n\n"
            f"> ☁️ Media URL: `{current_cf}`\n"
            f"> ▲ Website: `{vercel_url}`\n"
            f"> 📦 FileStore: `@{fs_user}`\n"
            f"> 🤖 Clients: `{len(session_manager.get_all_clients())}`\n"
            f"> ⚡ Session: {sess_line}\n\n"
            "**Quick Actions**\n"
            "• Tap **Session String** below to enable high-speed downloads & streaming (Premium sessions get priority).\n"
            "• `/fspanel` — FileStore admins, FSub, auto-delete\n"
            "• `/addbots` — add helper bot tokens\n"
            "• `/username` / `/password` — website panel login"
        )
        kb = _kb([
            [build_button("⚡ Session String (Speed Boost)", callback_data="pnl:sess")],
            [build_button("📦 FileStore /fspanel", callback_data="fsp:open")],
            [build_button("🛠️ Open Website Panel", url=f"{base}/panel")],
            [build_button("🔄 Refresh Panel", callback_data="pnl:home")],
        ])
        return text, kb

    def _build_session_panel():
        st = session_manager.get_panel_session_status()
        if st.get("connected"):
            tier = "⭐ **Telegram Premium** (priority lane active)" if st.get("is_premium") else "Standard User Account (priority lane active)"
            uname = f"@{st['username']}" if st.get("username") else "—"
            text = (
                "⚡ **HITLER YT · Session String**\n\n"
                "> Status: ✅ **Connected**\n"
                f"> Account: `{st.get('name', 'User')}` ({uname})\n"
                f"> Tier: {tier}\n"
                f"> Data Center: `DC{st.get('dc_id', '?')}`\n"
                f"> Key: `{st.get('masked', '***')}`\n\n"
                f"All downloads and streaming automatically prioritize this session on **{st.get('engine', 'cbgram (128 workers)')}** for maximum speed."
            )
            kb = _kb([
                [build_button("🧪 Test Ping & Status", callback_data="pnl:sess_test")],
                [build_button("🔄 Replace Session String", callback_data="pnl:sess_set")],
                [build_button("🗑 Remove Session String", callback_data="pnl:sess_del")],
                [build_button("⬅ Back to /panel", callback_data="pnl:home")],
            ])
        else:
            text = (
                "⚡ **HITLER YT · Session String**\n\n"
                "> Status: ❌ **Not configured**\n\n"
                "Add a cbgram user **Session String** to boost download & streaming speed across the entire website.\n"
                "If the account has **Telegram Premium**, it automatically receives top-priority MTProto lanes for faster HD/4K streaming.\n\n"
                "🔒 Your message containing the session string is deleted immediately after saving."
            )
            kb = _kb([
                [build_button("➕ Add Session String", callback_data="pnl:sess_set")],
                [build_button("⬅ Back to /panel", callback_data="pnl:home")],
            ])
        return text, kb

    async def _handle_panel_session_text_input(client, message: Message, user):
        _awaiting_panel_session.discard(user.id)
        raw = (message.text or "").strip()
        try:
            await message.delete()
        except Exception:
            pass
        if raw.lower() in ("/cancel", "cancel"):
            txt, kb = _build_session_panel()
            return await client.send_message(message.chat.id, "Cancelled.\n\n" + txt, reply_markup=kb)

        status_msg = await client.send_message(message.chat.id, "⏳ Connecting & verifying session string…")
        res = await session_manager.apply_panel_session_string(raw, persist=True)
        if not res.get("ok"):
            return await status_msg.edit_text(
                f"❌ **Session string failed**\n\n`{res.get('error', 'Unknown error')}`",
                reply_markup=_kb([
                    [build_button("🔄 Try Again", callback_data="pnl:sess_set")],
                    [build_button("⬅ Back to /panel", callback_data="pnl:home")],
                ]),
            )
        txt, kb = _build_session_panel()
        await status_msg.edit_text("✅ **Session string saved & active!**\n\n" + txt, reply_markup=kb)

    @bot.on_callback_query(filters.regex(r"^pnl:"))
    async def panel_callback_handler(client, cq):
        user = cq.from_user
        await refresh_runtime_admin_cache()
        if not user or not _is_admin_user(user.id):
            return await cq.answer("🚫 Admins only.", show_alert=True)
        action = (cq.data or "").split(":", 1)[1]
        try:
            web_base = (await get_active_website_url()) or settings.BASE_URL
            base = str(web_base or "").rstrip("/") or "https://example.com"
        except Exception:
            base = str(getattr(settings, "BASE_URL", "") or "").rstrip("/") or "https://example.com"

        if action == "home":
            _awaiting_panel_session.discard(user.id)
            txt, kb = await _build_main_panel_home(base)
            await cq.message.edit_text(txt, reply_markup=kb)
            return await cq.answer("Refreshed")
        if action == "sess":
            _awaiting_panel_session.discard(user.id)
            txt, kb = _build_session_panel()
            await cq.message.edit_text(txt, reply_markup=kb)
            return await cq.answer()
        if action == "sess_set":
            _awaiting_panel_session.add(user.id)
            await cq.message.edit_text(
                "📥 **Send your Session String**\n\n"
                "Paste a single-line cbgram user session string below.\n"
                "• Your message will be **deleted immediately** after reading.\n"
                "• If it is a **Telegram Premium** account, full-speed priority streaming activates automatically.\n\n"
                "Send `/cancel` or tap Cancel to go back.",
                reply_markup=_kb([[build_button("✖ Cancel", callback_data="pnl:sess")]]),
            )
            return await cq.answer()
        if action == "sess_test":
            res = await session_manager.test_panel_session_string()
            if not res.get("ok"):
                return await cq.answer(f"Failed: {res.get('error', 'error')}"[:180], show_alert=True)
            tier = "Premium ⭐" if res.get("is_premium") else "Standard"
            return await cq.answer(f"✅ Active · {res['ping_ms']} ms · {tier}", show_alert=True)
        if action == "sess_del":
            await session_manager.remove_panel_session_string()
            txt, kb = _build_session_panel()
            await cq.message.edit_text("🗑 **Session string removed.**\n\n" + txt, reply_markup=kb)
            return await cq.answer("Removed")
        return await cq.answer()

    @bot.on_message(filters.command("panel") & filters.private)
    async def panel_command_handler(client, message: Message):
        """Main control panel with live Session String speed boost configuration (admins)."""
        user = message.from_user
        if not user or user.is_bot:
            return
        await refresh_runtime_admin_cache()
        if not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        try:
            web_base = (await get_active_website_url()) or settings.BASE_URL
            base = str(web_base or "").rstrip("/") or "https://example.com"
        except Exception:
            base = str(getattr(settings, "BASE_URL", "") or "").rstrip("/") or "https://example.com"
        txt, kb = await _build_main_panel_home(base)
        await message.reply(txt, reply_markup=kb)


    @bot.on_message(filters.command(["categories", "edit", "manage"]))
    async def cms_admin_commands(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        web_base = (await get_active_website_url()) or settings.BASE_URL
        base = str(web_base).rstrip("/")
        cmd = (message.text or "").split(maxsplit=1)[0].split("@")[0].lower()
        if cmd == "/categories":
            reply = getattr(message, "reply_to_message", None)
            if reply:
                source_text = (getattr(reply, "text", None) or getattr(reply, "caption", None) or "")
                match = re.search(r"/title/([a-z0-9-]+)", source_text, re.I)
                if not match:
                    return await message.reply("Reply to a published /title/ page link to assign its category.")
                page_slug = match.group(1)
                if not await db.catalog_pages.find_one({"slug": page_slug}):
                    return await message.reply("That catalog page was not found.")
                available = await db.catalog_categories.find({}).to_list(None)
                rows = []
                for cat in available:
                    pending_id = secrets.token_hex(5)
                    await db.cms_pending.insert_one({"_id": pending_id, "action": "category", "page_slug": page_slug, "category_slug": cat["slug"]})
                    rows.append([build_button(cat["name"], callback_data=f"cmscat:{pending_id}")])
                return await message.reply("Choose a category for this page:", reply_markup=_kb(rows))
            cats = await db.catalog_categories.find({}, {"_id": 0}).to_list(None)
            names = "\n".join(f"• {c['name']}" for c in cats) or "No categories created yet."
            return await message.reply(
                f"🗂️ **Categories**\n\n{names}\n\nCreate or manage unlimited categories in the dashboard.",
                reply_markup=_kb([[build_button("➕ Create / Manage Categories", url=f"{base}/panel")]]),
            )
        if cmd == "/edit":
            return await message.reply(
                "✏️ Page editor\n\nEdit page metadata, poster, categories, unlimited groups and buttons in the dashboard.",
                reply_markup=_kb([[build_button("✏️ Open Page Editor", url=f"{base}/panel")]]),
            )
        if cmd == "/manage":
            target = (message.text or "").split(maxsplit=1)[1].strip() if len((message.text or "").split(maxsplit=1)) > 1 else ""
            match = re.search(r"/title/([a-z0-9-]+)", target, re.I)
            if match:
                page = await db.catalog_pages.find_one({"slug": match.group(1).lower()}, {"_id": 0, "title": 1})
                if not page:
                    return await message.reply("❌ Page link not found in the shared catalog.")
                panel_url = f"{base}/panel?page={match.group(1).lower()}"
                return await message.reply(
                    f"✏️ **Editing: {page.get('title', match.group(1))}**",
                    reply_markup=_kb([[build_button("Open selected page editor", url=panel_url)]]),
                )
            if target:
                safe = re.escape(target[:100])
                page = await db.catalog_pages.find_one({"title": {"$regex": safe, "$options": "i"}}, {"_id": 0, "slug": 1, "title": 1})
                if page:
                    return await message.reply(
                        f"✏️ **Editing: {page['title']}**",
                        reply_markup=_kb([[build_button("Open selected page editor", url=f"{base}/panel?page={page['slug']}")]]),
                    )
            return await message.reply(
                "🛠️ **Manage website & bot**\nUse `/manage page name` or `/manage https://your-site/title/page-slug` to open a selected page. Open the dashboard for all settings and pages.",
                reply_markup=_kb([[build_button("🛠️ Open Manage Panel", url=f"{base}/panel")]]),
            )
        current_cf = (await get_active_cloudflare_url()) or "Auto-detecting..."
        vercel_url = (await settings_col.find_one({"key": "vercel_url"}) or {}).get("value") or "Detected automatically on first Vercel visit"
        website_doc = await settings_col.find_one({"key": "website_urls"}) or {}
        website_urls = website_doc.get("value", [])
        if not isinstance(website_urls, list):
            website_urls = [str(website_urls)] if website_urls else []
        website_urls = [u for u in website_urls if not is_trycloudflare_url(str(u))]
        website_lines = "\n".join(f"• `{url}`" for url in website_urls) or "Waiting for first Vercel visit"
        return await message.reply(
            "🔐 **HITLER YT · Control Panel**\n\n"
            f"> ☁️ **Auto ngrok Stream/Download/Button URL:** `{current_cf}`\n"
            f"> ▲ **Vercel Website URL (Website Only):** `{vercel_url}`\n"
            f"> 🤖 **Active Booster Clients:** `{len(session_manager.get_all_clients())}` (use `/addbots` to add more)\n\n"
            f"**Registered Vercel website domains**\n{website_lines}\n\n"
            "**Panel login management**\n"
            "• `/username new_username` — change the website panel username\n"
            "• `/password new_password` — change the website panel password (10+ characters)\n"
            "• `/addbots` — add unlimited bot tokens to boost download speeds\n\n"
            "The ngrok public URL is auto-detected and automatically replaces all button URL domains and generates all download & stream links, while Vercel serves the website.",
            reply_markup=_kb([[build_button("Open HITLER YT Website Panel", url=f"{base}/panel")]]),
        )

    @bot.on_message(filters.command("backendurl"))
    async def backendurl_handler(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access**")
        args = (message.text or "").split(maxsplit=1)
        current = (await get_active_cloudflare_url()) or settings.BACKEND_URL or "Auto-detecting"
        if len(args) < 2:
            return await message.reply(
                "☁️ **ngrok Tunnel URL**\n\n"
                f"> Current Auto ngrok URL: `{current}`\n\n"
                "Usage: `/backendurl https://your-domain.ngrok-free.app`\n"
                "This URL is auto-detected by the VPS and automatically used for all download links, stream links, and button URLs."
            )
        candidate = args[1].strip()
        try:
            candidate = normalize_public_base_url(candidate)
            now = datetime.datetime.utcnow()
            await settings_col.update_one(
                {"key": "backend_url"},
                {"$set": {"value": candidate, "updated_by": user.id, "updated_at": now}},
                upsert=True,
            )
            await settings_col.update_one(
                {"key": "cloudflare_url"},
                {"$set": {"value": candidate, "updated_by": user.id, "updated_at": now}},
                upsert=True,
            )
            if is_trycloudflare_url(candidate) or settings.BASE_URL.startswith(("http://localhost", "http://127.0.0.1")) or is_trycloudflare_url(settings.BASE_URL):
                await settings_col.update_one(
                    {"key": "base_url"},
                    {"$set": {"value": candidate, "updated_by": user.id, "updated_at": now}},
                    upsert=True,
                )
                settings.BASE_URL = candidate
                os.environ["BASE_URL"] = candidate
            settings.BACKEND_URL = candidate
            rewritten = await rewrite_all_stored_catalog_buttons(candidate)
            await message.reply(
                "✅ **ngrok URL Saved & Synced!**\n\n"
                f"> ☁️ **ngrok URL:** `{candidate}`\n"
                f"> 🔄 **Catalog Pages Rewritten:** `{rewritten}`\n\n"
                "All download links (`/dl/`), stream links (`/watch/`, `/stream/`), and website button URLs now use this ngrok URL."
            )
        except ValueError as exc:
            await message.reply(f"❌ Invalid backend URL: `{html.escape(str(exc))}`")
        except Exception:
            logger.exception("Failed to save backend URL")
            await message.reply("❌ Could not save backend URL. Check the MongoDB connection.")


    @bot.on_message(filters.command("ip"))
    async def ip_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access**")
        from app.utils.duckdns import get_duckdns_config, get_public_ip
        wait_msg = await message.reply("🔍 Detecting VPS public IP...")
        ip = await get_public_ip()
        port = str(os.getenv("PORT") or getattr(settings, "PORT", None) or "8000").strip()
        dom, _ = await get_duckdns_config()
        from app.utils.dynu import get_dynu_config
        dynu_cfg = await get_dynu_config()
        if not ip:
            return await wait_msg.edit_text("❌ Could not detect VPS public IP.")
        direct_url = f"http://{ip}" if port == "80" else f"http://{ip}:{port}"
        duck_http = f"http://{dom}.duckdns.org" if port == "80" else f"http://{dom}.duckdns.org:{port}"
        lines = [
            "🌐 **VPS Public IP for DuckDNS**\n",
            f"> 🖥 **Public IPv4:** `{ip}`",
            f"> 🔌 **App Port:** `{port}`",
            f"> 🔗 **Direct IP URL:** `{direct_url}`",
        ]
        if dom:
            lines.append(f"> 🦆 **DuckDNS Host:** `{dom}.duckdns.org`")
            lines.append(f"> 🌐 **DuckDNS HTTP URL:** `{duck_http}`")
            lines.append(f"> 🔒 **DuckDNS HTTPS URL:** `https://{dom}.duckdns.org`")
        if dynu_cfg.get("domain"):
            lines.append(f"> 🌐 **Dynu Host:** `{dynu_cfg['domain']}` (https://{dynu_cfg['domain']})")
        lines.append("\n💡 Paste this IP in duckdns.org/dynu.com or run `/duckdns` / `/dynu`.")
        await wait_msg.edit_text("\n".join(lines))

    @bot.on_message(filters.command("duckdns"))
    async def duckdns_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access**")
        from app.utils.duckdns import (
            get_duckdns_config,
            get_public_ip,
            normalize_duckdns_domain,
            probe_duckdns_url,
            update_duckdns_once,
        )
        args = (message.text or "").split()
        if len(args) < 2:
            dom, tok = await get_duckdns_config()
            ip = await get_public_ip()
            port = str(os.getenv("PORT") or getattr(settings, "PORT", None) or "8000").strip()
            masked = (tok[:4] + "..." + tok[-4:]) if len(tok) > 8 else ("set" if tok else "not set")
            url_doc = await settings_col.find_one({"key": "duckdns_url"}) or {}
            return await message.reply(
                "🦆 **DuckDNS Dynamic DNS**\n\n"
                f"> 🌐 **Domain:** `{dom + '.duckdns.org' if dom else 'Not configured'}`\n"
                f"> 🖥 **VPS IP:** `{ip or 'unknown'}` (Port `{port}`)\n"
                f"> 🔗 **Active DuckDNS URL:** `{url_doc.get('value') or 'not set'}`\n"
                f"> 🔑 **Token:** `{masked}`\n\n"
                "**Usage:**\n"
                "• `/duckdns <subdomain> <token>` — Sync IP, test URL & activate\n"
                "• `/duckdns off` — Disable DuckDNS updater\n"
                "• `/ip` — Get VPS public IPv4"
            )
        if args[1].lower() in ("off", "disable", "clear"):
            await settings_col.delete_many({"key": {"$in": ["duckdns_domain", "duckdns_token", "duckdns_url"]}})
            return await message.reply("🦆 DuckDNS updater disabled.")
        if len(args) < 3:
            return await message.reply("⚠️ Usage: `/duckdns <subdomain> <token>`")
        dom = normalize_duckdns_domain(args[1])
        tok = args[2].strip()
        status = await message.reply(f"🦆 Updating `{dom}.duckdns.org` with VPS IP...")
        ok, res, ip = await update_duckdns_once(dom, tok)
        if not ok:
            return await status.edit_text(f"❌ **DuckDNS update failed:** `{res}`")
        port = int(str(os.getenv("PORT") or getattr(settings, "PORT", None) or "8000").strip())
        best_url, reachable = await probe_duckdns_url(dom, port)
        now = datetime.datetime.utcnow()
        await settings_col.update_one({"key": "duckdns_domain"}, {"$set": {"value": dom, "updated_by": user.id, "updated_at": now}}, upsert=True)
        await settings_col.update_one({"key": "duckdns_token"}, {"$set": {"value": tok, "updated_by": user.id, "updated_at": now}}, upsert=True)
        await settings_col.update_one({"key": "duckdns_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
        if reachable:
            settings.BACKEND_URL = best_url
            os.environ["BACKEND_URL"] = best_url
            await settings_col.update_one({"key": "backend_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
            await settings_col.update_one({"key": "cloudflare_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
            if not await get_active_vercel_website_url():
                settings.BASE_URL = best_url
                os.environ["BASE_URL"] = best_url
                await settings_col.update_one({"key": "base_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
            rewritten = 0
            try:
                rewritten = await rewrite_all_stored_catalog_buttons(best_url)
            except Exception:
                pass
            reach_note = f"✅ **Reachable:** `{best_url}` (auto-activated, `{rewritten}` catalog pages updated)"
        else:
            reach_note = (
                f"⚠️ **DNS Updated, but `{best_url}/health` is not reachable externally yet.**\n"
                f"• Open port `{port}` in your VPS firewall (`ufw allow {port}/tcp`) or put Nginx/Caddy HTTPS on port `443` pointing to `127.0.0.1:{port}`.\n"
                f"• Meanwhile your `trycloudflare.com` tunnel stays active so the site never breaks."
            )
        await status.edit_text(
            "✅ **DuckDNS Updated!**\n\n"
            f"> 🌐 **Host:** `{dom}.duckdns.org` (`{res}`)\n"
            f"> 🖥 **Synced IP:** `{ip or 'auto'}`\n"
            f"{reach_note}"
        )

    async def _try_delete_secret_msg(message: Message) -> None:
        try:
            await message.delete()
        except Exception:
            pass

    @bot.on_message(filters.command("dynu"))
    async def dynu_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access**")

        from app.utils.dynu import (
            clear_dynu_config,
            get_full_config,
            get_public_ip,
            is_method_ready,
            mask_secret,
            save_dynu_setting,
            sync_activate_detailed,
            verify_dns_ip,
        )

        args = (message.text or "").split()
        sub = args[1].lower() if len(args) > 1 else ""

        if sub in ("off", "disable", "clear"):
            await clear_dynu_config()
            return await message.reply("🛑 **Dynu configuration and stored credentials cleared.**")

        if sub == "method":
            target_method = args[2].lower() if len(args) > 2 else ""
            alias_map = {
                "apikey": "api_key",
                "api_key": "api_key",
                "key": "api_key",
                "oauth": "oauth2",
                "oauth2": "oauth2",
                "ddns": "ddns",
                "nic": "ddns",
            }
            chosen = alias_map.get(target_method, "")
            if not chosen:
                return await message.reply(
                    "⚠️ Usage: `/dynu method <api_key|oauth2|ddns>`"
                )
            await save_dynu_setting("dynu_method", chosen, encrypt=False, updated_by=user.id)
            cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            note = "Run `/dynu test` to verify." if ready else reason
            return await message.reply(f"✅ Active Dynu method set to `{chosen}`.\n{note}")

        if sub == "test":
            cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            if not ready:
                return await message.reply(f"⚠️ {reason}")
            status = await message.reply(
                f"🔄 Testing Dynu (`{cfg['method']}`), verifying DNS/IP & probing `/health`…"
            )
            ok, res, ip, url, reach, details = await sync_activate_detailed(user.id)
            if not ok:
                return await status.edit_text(
                    f"❌ **Dynu update failed** (`{cfg['method']}`)\n"
                    f"> Error: `{res}`\n"
                    f"> Public IP: `{ip or 'unknown'}`"
                )
            dns_ips = ", ".join(details.get("dns_ips") or []) or "none resolved"
            dns_match = "✅ Matches VPS IP" if details.get("dns_match") else "⚠️ Propagation pending / mismatch"
            health_code = details.get("health_status")
            health_str = f"HTTP {health_code}" if health_code else ("OK" if reach else "unreachable")
            extra_note = ""
            if not reach:
                local_ok = details.get("local_healthy")
                extra_note = (
                    "\n\n⚠️ **External `/health` is unreachable** "
                    + ("(local app is healthy — open ports `80`/`443` and re-run `./deploy.vps` to configure Caddy HTTPS reverse proxy)."
                       if local_ok else "(local app `/health` did not respond; check container logs).")
                )
            return await status.edit_text(
                f"✅ **Dynu Verified & Updated** (`{details.get('method')}`)\n\n"
                f"> **Result:** `{res}`\n"
                f"> **VPS Public IP:** `{ip or 'unknown'}`\n"
                f"> **DNS Resolved IP(s):** `{dns_ips}` ({dns_match})\n"
                f"> **Active URL:** `{url}`\n"
                f"> **Health Check:** `{reach}` ({health_str})"
                + extra_note
            )

        cfg = await get_full_config()
        ip = await get_public_ip()
        dns_info = await verify_dns_ip(cfg["hostname"], ip) if cfg["hostname"] else {"resolved_ips": [], "matches": False}
        dns_ips_str = ", ".join(dns_info.get("resolved_ips") or []) or "not resolved"
        method_label = cfg["method"] or "not selected"
        oauth_state = "not set"
        if cfg["oauth_client_id"] and cfg["oauth_client_secret"]:
            if cfg["oauth_token"] and cfg["oauth_expires_at"] > 0:
                rem = max(0, int(cfg["oauth_expires_at"] - datetime.datetime.utcnow().timestamp()))
                oauth_state = f"configured (token {'valid ' + str(rem // 60) + 'm' if rem > 0 else 'expired, auto-refreshes'})"
            else:
                oauth_state = "configured (token fetched on test/update)"

        return await message.reply(
            "🌐 **Dynu DDNS & API Control Panel**\n\n"
            f"> **Active Method:** `{method_label}`\n"
            f"> **Hostname:** `{cfg['hostname'] or 'not set'}`\n"
            f"> **API Key:** `{mask_secret(cfg['api_key'])}`\n"
            f"> **OAuth2:** `{oauth_state}`\n"
            f"> **DDNS User / Pass:** `{cfg['username'] or 'not set'}` / `{mask_secret(cfg['password'])}`\n"
            f"> **VPS Public IP:** `{ip or 'unknown'}`\n"
            f"> **DNS Resolved IP(s):** `{dns_ips_str}`\n"
            f"> **Active URL:** `{cfg['dynu_url'] or 'not set'}`\n\n"
            "**Setup Guide (choose ONE method):**\n"
            "1️⃣ **API Key (Recommended REST v2)**\n"
            "   • `/dynuhost your-host.dynu.net`\n"
            "   • `/dynukey YOUR_DYNU_API_KEY`\n"
            "2️⃣ **OAuth2 (Auto-refreshing Bearer token)**\n"
            "   • `/dynuhost your-host.dynu.net`\n"
            "   • `/dynuoauth CLIENT_ID CLIENT_SECRET`\n"
            "3️⃣ **DDNS IP Update Protocol (/nic/update)**\n"
            "   • `/dynuhost your-host.dynu.net`\n"
            "   • `/dynuuser YOUR_DYNU_USERNAME`\n"
            "   • `/dynupass YOUR_DDNS_PASSWORD`\n\n"
            "**Management Commands:**\n"
            "• `/dynu test` — update IP, verify DNS & probe `/health`\n"
            "• `/dynu method <api_key|oauth2|ddns>` — switch active method\n"
            "• `/dynu off` — clear all Dynu credentials & settings\n\n"
            "🔒 Credentials are encrypted at rest. Send secret commands in private DM."
        )

    @bot.on_message(filters.command(["dynuhost", "dynukey", "dynuoauth", "dynuuser", "dynupass", "dynu_test"]))
    async def dynu_value_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access**")

        from app.utils.dynu import (
            get_full_config,
            is_method_ready,
            is_valid_fqdn,
            mask_secret,
            normalize_dynu_host,
            save_dynu_setting,
        )

        raw_text = (message.text or "").strip()
        cmd = (
            message.command[0]
            if getattr(message, "command", None)
            else raw_text.split()[0].lstrip("/")
        ).lower()

        if cmd == "dynu_test":
            return await message.reply("Use `/dynu test` to run Dynu update and verification.")

        parts = raw_text.split(maxsplit=1)
        val = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "dynukey":
            if not val:
                return await message.reply("⚠️ Usage: `/dynukey <your_dynu_api_key>`")
            await save_dynu_setting("dynu_api_key", val, encrypt=True, updated_by=user.id)
            await save_dynu_setting("dynu_method", "api_key", encrypt=False, updated_by=user.id)
            await _try_delete_secret_msg(message)
            cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            return await message.reply(
                f"✅ **Dynu API Key saved securely** (`{mask_secret(val)}`, method: `api_key`).\n"
                + ("Run `/dynu test` to update and verify." if ready else reason)
            )

        if cmd == "dynuoauth":
            creds = val.split() if " " in val else (val.split(":", 1) if ":" in val else [])
            if len(creds) != 2 or not creds[0].strip() or not creds[1].strip():
                return await message.reply(
                    "⚠️ Usage: `/dynuoauth <client_id> <client_secret>` (or `client_id:client_secret`)"
                )
            cid, csec = creds[0].strip(), creds[1].strip()
            await save_dynu_setting("dynu_oauth_client_id", cid, encrypt=True, updated_by=user.id)
            await save_dynu_setting("dynu_oauth_client_secret", csec, encrypt=True, updated_by=user.id)
            await save_dynu_setting("dynu_oauth_token", "", encrypt=False, updated_by=user.id)
            await save_dynu_setting("dynu_oauth_expires_at", 0.0, encrypt=False, updated_by=user.id)
            await save_dynu_setting("dynu_method", "oauth2", encrypt=False, updated_by=user.id)
            await _try_delete_secret_msg(message)
            cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            return await message.reply(
                f"✅ **Dynu OAuth2 credentials saved securely** (`{mask_secret(cid)}`, method: `oauth2`).\n"
                + ("Run `/dynu test` to fetch token, update IP & verify." if ready else reason)
            )

        if cmd == "dynuhost":
            host = normalize_dynu_host(val)
            if not is_valid_fqdn(host):
                return await message.reply(
                    "⚠️ Enter a valid full Dynu hostname, such as `mybot.dynu.net` or `name.webredirect.org`."
                )
            await save_dynu_setting("dynu_hostname", host, encrypt=False, updated_by=user.id)
            cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            return await message.reply(
                f"✅ **Dynu hostname saved:** `{host}`\n"
                + ("Run `/dynu test` to update and verify." if ready else reason)
            )

        if cmd == "dynuuser":
            if not val:
                return await message.reply("⚠️ Usage: `/dynuuser <dynu_username>`")
            await save_dynu_setting("dynu_username", val, encrypt=False, updated_by=user.id)
            cfg = await get_full_config()
            if cfg.get("password") or not cfg.get("method"):
                await save_dynu_setting("dynu_method", "ddns", encrypt=False, updated_by=user.id)
                cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            return await message.reply(
                f"✅ **Dynu DDNS username saved:** `{val}`\n"
                + ("Run `/dynu test` to update and verify." if ready else reason)
            )

        if cmd == "dynupass":
            if not val:
                return await message.reply("⚠️ Usage: `/dynupass <dynu_ddns_password>`")
            await save_dynu_setting("dynu_password", val, encrypt=True, updated_by=user.id)
            await save_dynu_setting("dynu_method", "ddns", encrypt=False, updated_by=user.id)
            await _try_delete_secret_msg(message)
            cfg = await get_full_config()
            ready, reason = is_method_ready(cfg)
            return await message.reply(
                f"✅ **Dynu DDNS password saved securely** (`{mask_secret(val)}`, method: `ddns`).\n"
                + ("Run `/dynu test` to update and verify." if ready else reason)
            )


    @bot.on_message(filters.command(["dyn6", "dynv6"]))
    async def dynv6_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply("🚫 **Unauthorized Access**")
        from app.utils.dynv6 import (
            get_dynv6_config,
            get_public_ip,
            normalize_dynv6_zone,
            probe_dynv6_url,
            sync_and_activate_dynv6,
            update_dynv6_once,
        )
        args = (message.text or "").split()
        if len(args) < 2:
            zone, tok = await get_dynv6_config()
            ip = await get_public_ip()
            port = str(os.getenv("PORT") or getattr(settings, "PORT", None) or "8000").strip()
            masked = (tok[:4] + "..." + tok[-4:]) if len(tok) > 8 else ("set" if tok else "not set")
            url_doc = await settings_col.find_one({"key": "dynv6_url"}) or {}
            st_doc = await settings_col.find_one({"key": "dynv6_last_status"}) or {}
            return await message.reply(
                "🌐 **Dynv6 Dynamic DNS (`dynv6.com`)**\n\n"
                f"> 🏷 **Zone / Hostname:** `{zone or 'Not configured'}`\n"
                f"> 🖥 **VPS IP:** `{ip or 'unknown'}` (Port `{port}`)\n"
                f"> 🔗 **Active Dynv6 URL:** `{url_doc.get('value') or 'not set'}`\n"
                f"> 📡 **Last Status:** `{st_doc.get('value') or 'none'}`\n"
                f"> 🔑 **Token:** `{masked}`\n\n"
                "**Usage:**\n"
                "• `/dyn6 <zone.dynv6.net> <token>` — Sync IP, test URL & activate\n"
                "• `/dyn6 test` — Re-sync & verify current Dynv6 config\n"
                "• `/dyn6 off` — Disable Dynv6 updater\n"
                "• `/ip` — Get VPS public IPv4"
            )
        sub = args[1].lower()
        if sub in ("off", "disable", "clear"):
            await settings_col.delete_many({"key": {"$in": ["dynv6_zone", "dynv6_token", "dynv6_url", "dynv6_last_status"]}})
            return await message.reply("🌐 Dynv6 updater disabled.")
        if sub == "test":
            status = await message.reply("🌐 Testing Dynv6 sync & HTTPS reachability...")
            ok, res, ip, best_url, reachable = await sync_and_activate_dynv6(updated_by=user.id)
            if not ok:
                return await status.edit_text(f"❌ **Dynv6 test failed:** `{res}`")
            return await status.edit_text(
                "✅ **Dynv6 Test Passed!**\n\n"
                f"> 🔗 **URL:** `{best_url}`\n"
                f"> 🖥 **IP:** `{ip or 'auto'}` (`{res}`)\n"
                f"> 🌐 **Reachable:** `{'Yes' if reachable else 'Not yet (check Caddy/ports 80 & 443)'}`"
            )
        if len(args) < 3:
            return await message.reply("⚠️ Usage: `/dyn6 <zone.dynv6.net> <token>`")
        zone = normalize_dynv6_zone(args[1])
        tok = args[2].strip()
        status = await message.reply(f"🌐 Updating `{zone}` on dynv6.com with VPS IP...")
        ok, res, ip = await update_dynv6_once(zone, tok)
        if not ok:
            return await status.edit_text(f"❌ **Dynv6 update failed:** `{res}`")
        port = int(str(os.getenv("PORT") or getattr(settings, "PORT", None) or "8000").strip())
        best_url, reachable = await probe_dynv6_url(zone, port)
        now = datetime.datetime.utcnow()
        await settings_col.update_one({"key": "dynv6_zone"}, {"$set": {"value": zone, "updated_by": user.id, "updated_at": now}}, upsert=True)
        await settings_col.update_one({"key": "dynv6_token"}, {"$set": {"value": tok, "updated_by": user.id, "updated_at": now}}, upsert=True)
        await settings_col.update_one({"key": "dynv6_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
        await settings_col.update_one({"key": "dynv6_last_status"}, {"$set": {"value": f"{res} ({best_url})", "updated_at": now}}, upsert=True)
        if reachable:
            settings.BACKEND_URL = best_url
            os.environ["BACKEND_URL"] = best_url
            await settings_col.update_one({"key": "backend_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
            await settings_col.update_one({"key": "cloudflare_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
            if not await get_active_vercel_website_url():
                settings.BASE_URL = best_url
                os.environ["BASE_URL"] = best_url
                await settings_col.update_one({"key": "base_url"}, {"$set": {"value": best_url, "updated_by": user.id, "updated_at": now}}, upsert=True)
            rewritten = 0
            try:
                rewritten = await rewrite_all_stored_catalog_buttons(best_url)
            except Exception:
                pass
            reach_note = f"✅ **Reachable:** `{best_url}` (auto-activated, `{rewritten}` catalog pages updated)"
        else:
            reach_note = (
                f"⚠️ **DNS Updated, but `{best_url}/health` is not reachable externally yet.**\n"
                f"• Re-run `export dns=dyn6 && bash deploy.vps` or point Caddy/Nginx HTTPS (`443`) to `127.0.0.1:{port}` and open ports `80, 443`.\n"
                f"• Meanwhile your tunnel/fallback remains active."
            )
        await status.edit_text(
            "✅ **Dynv6 Updated!**\n\n"
            f"> 🌐 **Zone:** `{zone}` (`{res}`)\n"
            f"> 🖥 **Synced IP:** `{ip or 'auto'}`\n"
            f"{reach_note}"
        )

    @bot.on_message(filters.command("baseurl"))
    async def baseurl_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply(
                "🚫 **Unauthorized Access**\n\n"
                "> Only authorized bot administrators can update the Base URL."
            )
        args = (message.text or "").split(maxsplit=1)
        if len(args) < 2:
            admin_url = await get_admin_base_url()
            current_cf = admin_url or (await get_active_cloudflare_url()) or settings.BASE_URL
            mode = "Admin Override (`/baseurl`)" if admin_url else "Auto-detected"
            return await message.reply(
                "🌐 **Base URL Management**\n\n"
                f"> 🔗 **Active Base URL:** `{current_cf}`\n"
                f"> ⚙️ **Mode:** {mode}\n"
                f"> 📢 **Updates Channel:** `{settings.UPDATE_CHANNEL_URL}`\n\n"
                "Set a custom URL everywhere (bot, FileStore bot, watch & download links):\n"
                "`/baseurl https://your-domain.com`\n"
                "Or reset to auto-detection: `/baseurl off`"
            )
        raw_arg = args[1].strip()
        if raw_arg.lower() in ("off", "clear", "reset", "auto"):
            await settings_col.delete_one({"key": "admin_base_url"})
            await db.site_settings.update_one({"_id": "runtime"}, {"$unset": {"admin_base_url": ""}})
            fallback = (await get_active_cloudflare_url()) or settings.BASE_URL
            return await message.reply(
                "🔄 **Admin Base URL Override Cleared**\n\n"
                f"> 🔗 **Active URL:** `{fallback}`\n"
                "*(Reverted to automatic tunnel / environment detection.)*"
            )
        try:
            new_url = normalize_public_base_url(raw_arg)
        except ValueError as exc:
            return await message.reply(
                "❌ **Invalid public Base URL**\n\n"
                f"> {html.escape(str(exc))}\n\n"
                "Use your public URL, for example: `/baseurl https://your-domain.com`"
            )
        try:
            now = datetime.datetime.utcnow()
            for key_name in ("admin_base_url", "base_url", "backend_url", "cloudflare_url", "vercel_url", "ngrok_url"):
                await settings_col.update_one(
                    {"key": key_name},
                    {"$set": {"value": new_url, "updated_by": user.id, "updated_at": now}},
                    upsert=True,
                )
            await settings_col.update_one(
                {"key": "website_urls"},
                {"$addToSet": {"value": new_url}, "$set": {"updated_at": now}},
                upsert=True,
            )
            settings.BASE_URL = new_url
            settings.BACKEND_URL = new_url
            settings.WEBSITE_URL = new_url
            os.environ["BASE_URL"] = new_url
            os.environ["WEBSITE_URL"] = new_url
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"admin_base_url": new_url, "updated_at": now}},
                upsert=True,
            )
            if _miniapp_client_token:
                try:
                    await _set_miniapp_menu_button(_miniapp_client_token, new_url)
                except Exception:
                    pass
            _FS_CFG_CACHE["ts"] = 0.0
            _FS_CFG_CACHE["val"] = None
            try:
                from app.cms import _SETTINGS_CACHE as _cms_sc
                _cms_sc["data"] = None
                _cms_sc["ts"] = 0.0
            except Exception:
                pass
            rewritten = await rewrite_all_stored_catalog_buttons(new_url)
            await message.reply(
                "🌐 **Base URL Updated Everywhere!**\n\n"
                f"> 🔗 **Active Base URL:** `{new_url}`\n"
                f"> 🔄 **Catalog Pages Rewritten:** `{rewritten}`\n"
                f"> 👤 **Updated By:** `{user.id}`\n\n"
                "✨ *Bot links, FileStore bot buttons, download links, stream links, and catalog pages now use this Base URL.*"
            )
        except Exception as e:
            logger.error("Error updating baseurl: %s", e)
            await message.reply(f"❌ **Error updating Base URL:** `{e}`")



    async def _miniapp_panel_text_and_kb():
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        ma_user = (runtime.get("miniapp_bot_username") or "").strip().lstrip("@")
        has_token = bool((runtime.get("miniapp_bot_token") or "").strip())
        fsubs = runtime.get("miniapp_fsub") or []
        force_ma = bool(runtime.get("miniapp_force", False))
        site_url = await _get_miniapp_website_url()
        fsub_txt = ", ".join(f"<code>{html.escape(str(x))}</code>" for x in fsubs) if fsubs else "<i>(none)</i>"
        txt = (
            "📱 <b>Website Mini App Bot</b>\n\n"
            f"• <b>Bot:</b> {('@' + html.escape(ma_user)) if ma_user else '<i>(not set)</i>'}"
            f"{' · active' if has_token else ''}\n"
            f"• <b>Website URL:</b> <code>{html.escape(site_url or 'not set')}</code>\n"
            f"• <b>Force Mini App:</b> {'✅ ON (website redirects to Telegram)' if force_ma else '❌ OFF'}\n"
            f"• <b>Force Subscribe:</b> {fsub_txt}\n\n"
            "Users must join all Force Subscribe channels/groups before opening the Mini App."
        )
        rows = [
            [
                build_button("🤖 Set / Change Bot Token", callback_data="miniapp_adm:token"),
                build_button("📢 Add Force Sub", callback_data="miniapp_adm:add_fsub"),
            ],
            [
                build_button(
                    "🔒 Force Mini App: ON (tap to disable)" if force_ma else "🔓 Force Mini App: OFF (tap to enable)",
                    callback_data="miniapp_adm:toggle_force",
                )
            ],
        ]
        if fsubs:
            rows.append([build_button("🗑 Clear Force Sub", callback_data="miniapp_adm:clear_fsub")])
        if has_token:
            rows.append([build_button("🛑 Stop & Disable Bot", callback_data="miniapp_adm:off")])
        rows.append([build_button("🔄 Refresh", callback_data="miniapp_adm:refresh"), build_button("❌ Close", callback_data="miniapp_adm:close")])
        return txt, _kb(rows)

    async def _activate_miniapp_token(token: str, reply_target):
        token = (token or "").strip()
        if not (":" in token and token.split(":", 1)[0].isdigit() and re.fullmatch(r"\d{6,16}:[A-Za-z0-9_-]{30,60}", token)):
            return await reply_target.reply("❌ Invalid bot token format. Send a valid token from @BotFather (e.g. `123456:ABC...`).")
        status_msg = await reply_target.reply("⏳ Starting Website Mini App bot…")
        try:
            info = await start_miniapp_client(token)
            uname = info.get("username") or ""
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {
                    "miniapp_bot_token": token,
                    "miniapp_bot_username": uname,
                    "updated_at": datetime.datetime.utcnow(),
                }},
                upsert=True,
            )
            try:
                await status_msg.delete()
            except Exception:
                pass
            txt, kb = await _miniapp_panel_text_and_kb()
            await reply_target.reply("✅ <b>Mini App Bot saved & started!</b>\n\n" + txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception as e:
            await status_msg.edit_text(f"❌ Failed to start Mini App bot:\n<code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)

    async def _handle_miniapp_text_input(c, message: Message, user):
        mode = _awaiting_miniapp.pop(user.id, None)
        raw = (message.text or "").strip()
        if not raw or raw.lower() in ("/cancel", "cancel"):
            return await message.reply("Cancelled Mini App setup.")
        if mode == "token":
            await _activate_miniapp_token(raw, message)
        elif mode == "fsub":
            from app.utils.fsub import _chat_ref
            parts = [p.strip() for p in re.split(r"[\s,]+", raw) if p.strip()]
            added = []
            runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
            cur = list(runtime.get("miniapp_fsub") or [])
            seen = {str(x).lower() for x in cur}
            for p in parts:
                ref = _chat_ref(p)
                if ref is not None and str(ref).lower() not in seen:
                    cur.append(ref)
                    seen.add(str(ref).lower())
                    added.append(str(ref))
            if not added:
                _awaiting_miniapp[user.id] = "fsub"
                return await message.reply("❌ Could not parse a valid channel/group `@username` or `-100...` ID. Try again or send /cancel.")
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"miniapp_fsub": cur, "updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
            txt, kb = await _miniapp_panel_text_and_kb()
            await message.reply(
                f"✅ Added Force Subscribe: {', '.join(added)}\n\n" + txt,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )

    @bot.on_message(filters.command("miniapp") & filters.private)
    async def miniapp_command(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        await refresh_runtime_admin_cache()
        if not _is_admin_user(user.id):
            return await message.reply("🚫 Only bot administrators can configure the Mini App bot.")
        args = (message.text or "").split(maxsplit=1)
        if len(args) > 1:
            arg = args[1].strip()
            if arg.lower() in ("force on", "force 1", "force enable"):
                if not ((await db.site_settings.find_one({"_id": "runtime"}) or {}).get("miniapp_bot_username")):
                    return await message.reply("❌ Set a Mini App bot token first using `/miniapp <bot_token>`.")
                await db.site_settings.update_one(
                    {"_id": "runtime"},
                    {"$set": {"miniapp_force": True, "updated_at": datetime.datetime.utcnow()}},
                    upsert=True,
                )
                txt, kb = await _miniapp_panel_text_and_kb()
                return await message.reply("🔒 <b>Force Mini App enabled!</b>\n\n" + txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            if arg.lower() in ("force off", "force 0", "force disable"):
                await db.site_settings.update_one(
                    {"_id": "runtime"},
                    {"$set": {"miniapp_force": False, "updated_at": datetime.datetime.utcnow()}},
                    upsert=True,
                )
                txt, kb = await _miniapp_panel_text_and_kb()
                return await message.reply("🔓 <b>Force Mini App disabled.</b>\n\n" + txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            if arg.lower() in ("off", "stop", "disable", "clear"):
                await stop_miniapp_client()
                await db.site_settings.update_one(
                    {"_id": "runtime"},
                    {"$unset": {"miniapp_bot_token": "", "miniapp_bot_username": ""}, "$set": {"miniapp_force": False, "updated_at": datetime.datetime.utcnow()}},
                    upsert=True,
                )
                return await message.reply("✅ Mini App bot stopped and removed.")
            return await _activate_miniapp_token(arg, message)

        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        if not (runtime.get("miniapp_bot_token") or "").strip():
            _awaiting_miniapp[user.id] = "token"
            _, kb = await _miniapp_panel_text_and_kb()
            return await message.reply(
                "📱 <b>Mini App Bot Setup</b>\n\n"
                "Send me the <b>Bot Token</b> from @BotFather (e.g. <code>123456:ABC...</code>).\n\n"
                "That bot will work <b>only for the Website Mini App</b> with Force Subscribe support.\n"
                "Send /cancel to abort.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        txt, kb = await _miniapp_panel_text_and_kb()
        await message.reply(txt, parse_mode=ParseMode.HTML, reply_markup=kb)

    @bot.on_callback_query(filters.regex(r"^miniapp_adm:(.+)$"))
    async def miniapp_admin_cb(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only.", show_alert=True)
        action = callback.matches[0].group(1)
        if action == "close":
            _awaiting_miniapp.pop(user.id, None)
            try:
                await callback.message.delete()
            except Exception:
                pass
            return await callback.answer()
        if action in ("refresh", "cancel"):
            _awaiting_miniapp.pop(user.id, None)
            await callback.answer("Refreshed" if action == "refresh" else "Cancelled")
            txt, kb = await _miniapp_panel_text_and_kb()
            return await callback.message.edit_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        if action == "token":
            _awaiting_miniapp[user.id] = "token"
            await callback.answer()
            return await callback.message.reply(
                "🤖 Send the <b>Bot Token</b> from @BotFather now (or /cancel):",
                parse_mode=ParseMode.HTML,
                reply_markup=_kb([[build_button("❌ Cancel", callback_data="miniapp_adm:cancel")]]),
            )
        if action == "add_fsub":
            _awaiting_miniapp[user.id] = "fsub"
            await callback.answer()
            return await callback.message.reply(
                "📢 Send the channel/group <code>@username</code>, <code>https://t.me/...</code> link, or <code>-100...</code> ID to add to Force Subscribe (make sure the bot is admin in that channel/group):",
                parse_mode=ParseMode.HTML,
                reply_markup=_kb([[build_button("❌ Cancel", callback_data="miniapp_adm:cancel")]]),
            )
        if action == "toggle_force":
            runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
            if not (runtime.get("miniapp_bot_username") or "").strip():
                return await callback.answer("Set a Mini App bot token first!", show_alert=True)
            new_val = not bool(runtime.get("miniapp_force", False))
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"miniapp_force": new_val, "updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
            await callback.answer("Force Mini App: " + ("ON" if new_val else "OFF"))
            txt, kb = await _miniapp_panel_text_and_kb()
            return await callback.message.edit_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        if action == "clear_fsub":
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$unset": {"miniapp_fsub": ""}, "$set": {"updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
            await callback.answer("Force Subscribe cleared!")
            txt, kb = await _miniapp_panel_text_and_kb()
            return await callback.message.edit_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        if action == "off":
            await stop_miniapp_client()
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$unset": {"miniapp_bot_token": "", "miniapp_bot_username": ""}, "$set": {"miniapp_force": False, "updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
            await callback.answer("Mini App bot stopped!")
            txt, kb = await _miniapp_panel_text_and_kb()
            return await callback.message.edit_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)


    @bot.on_message(filters.command("filestore") & filters.private)
    async def filestore_handler(client, message: Message):
        """Configure FileStore bot for deep-link file delivery.

        Usage:
          /filestore                        → show current setting
          /filestore @BotUsername           → set by username
          /filestore BotUsername            → same (without @)
          /filestore <bot_token>            → set by token, resolve username, start that bot
          /filestore off                    → clear / disable
        """
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id):
            return await message.reply(
                "🚫 **Unauthorized Access**\n\n"
                "> Only authorized bot administrators can configure FileStore."
            )

        args = (message.text or "").split(maxsplit=1)
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        current = (runtime.get("filestore_bot_username") or "").strip().lstrip("@")
        has_token = bool((runtime.get("filestore_bot_token") or "").strip())

        if len(args) < 2:
            status = f"@{current}" if current else "*(not set)*"
            token_note = " · token stored & bot started" if has_token else ""
            return await message.reply(
                "📦 **FileStore Bot**\n\n"
                f"> Current: `{status}`{token_note}\n\n"
                "Deep links look like:\n"
                f"`https://t.me/{current or 'YourBot'}?start=file_<code>`\n\n"
                "When a user opens that link, the FileStore bot sends the file in chat "
                "with **Watch** + **Download** buttons, then **auto-deletes after 5 minutes**.\n\n"
                "On title pages that have a **Watch** box, a matching **Telegram** box is "
                "generated automatically — same group/button names, but URLs become deep links "
                "(only for buttons whose URLs are this bot’s `/watch/` links).\n\n"
                "**Commands**\n"
                "• `/filestore @YourBotUsername` — set by username\n"
                "• `/filestore <bot_token>` — set by token, resolve username, **start** that bot\n"
                "• `/filestore off` — clear setting and stop secondary bot\n\n"
                "Tip: you can use the *same* bot (this one). Deep links with "
                "`/start file_<short_code>` are handled automatically."
            )

        value = args[1].strip()
        if value.lower() in ("off", "none", "disable", "clear", "0"):
            await stop_filestore_client()
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$unset": {"filestore_bot_username": "", "filestore_bot_token": ""},
                 "$set": {"updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
            return await message.reply("✅ FileStore cleared. Deep-links disabled; secondary bot stopped.")

        username = value
        token = None
        started_note = ""

        # Bot token form: 123456:ABC...
        if ":" in value and value.split(":", 1)[0].isdigit() and re.fullmatch(
            r"\d{6,16}:[A-Za-z0-9_-]{30,60}", value.strip()
        ):
            token = value.strip()
            status_msg = await message.reply("⏳ Resolving bot token and starting FileStore bot…")
            try:
                resolved = await resolve_bot_username_from_token(token)
                if not resolved:
                    # Fall back: if token is primary bot, use primary username
                    if token == (settings.BOT_TOKEN or "").strip():
                        me = await client.get_me()
                        resolved = (getattr(me, "username", None) or current or "").strip()
                if not resolved:
                    return await status_msg.edit_text(
                        "❌ Could not resolve a public username from that token.\n"
                        "Make sure the bot has a @username set in @BotFather.\n"
                        "Or use: `/filestore @YourBotUsername`"
                    )
                username = resolved
                start_info = await start_filestore_client(token, username=username)
                if start_info.get("same_as_primary"):
                    started_note = "\n> Using **this bot** (primary) for deep-link delivery."
                elif start_info.get("already_running"):
                    started_note = f"\n> Secondary FileStore bot **@{(start_info.get('username') or username)}** already running."
                else:
                    started_note = f"\n> Secondary FileStore bot **@{username}** started and listening for deep links."
                try:
                    await status_msg.delete()
                except Exception:
                    pass
            except Exception as e:
                logger.exception("FileStore token setup failed: %s", e)
                return await status_msg.edit_text(
                    f"❌ Failed to start FileStore bot from token:\n`{html.escape(str(e))}`"
                )
        else:
            username = username.lstrip("@").strip()

        username = username.lstrip("@").strip()
        if not username or not re.match(r"^[A-Za-z0-9_]{5,32}$", username):
            return await message.reply(
                "❌ Invalid bot username.\n"
                "Use: `/filestore @YourBotUsername`\n"
                "Or: `/filestore <bot_token>`"
            )

        update = {
            "filestore_bot_username": username,
            "updated_at": datetime.datetime.utcnow(),
        }
        if token:
            update["filestore_bot_token"] = token
        await db.site_settings.update_one(
            {"_id": "runtime"},
            {"$set": update},
            upsert=True,
        )
        await message.reply(
            "✅ **FileStore saved**\n\n"
            f"> Bot: `@{username}`{started_note}\n\n"
            "Deep links:\n"
            f"`https://t.me/{username}?start=file_<short_code>`\n\n"
            "• Title pages with a **Watch** box get a matching **Telegram** box "
            "(same group/button names; only buttons whose URLs are this bot’s `/watch/` links).\n"
            "• Delivered files include **Watch** + **Download** buttons and **auto-delete in 5 minutes**."
        )


    async def _fspanel_home_text() -> tuple[str, InlineKeyboardMarkup]:
        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        admins = await get_runtime_admins()
        fsubs = await get_runtime_fsub_ids()
        adel = await get_filestore_auto_delete_seconds()
        fs_user = (runtime.get("filestore_bot_username") or "").strip().lstrip("@") or "*(not set)*"
        if adel <= 0:
            adel_txt = "off"
        elif adel % 60 == 0:
            adel_txt = f"{adel // 60} min"
        else:
            adel_txt = f"{adel} sec"
        admin_lines = ", ".join(f"`{a}`" for a in admins) or "*(none)*"
        _fsub_modes = await get_fsub_modes()
        _all_fsubs = await get_all_fsub_channel_ids()
        fsub_lines = ", ".join(
            f"`{c}` ({'Request' if _fsub_modes.get(str(c), 'direct') == 'request' else 'Direct'})"
            for c in (_all_fsubs or fsubs)
        ) or "*(none)*"
        text = (
            "🛠 **FileStore Panel** (admins only)\n\n"
            f"> 📦 FileStore bot: `@{fs_user}`\n"
            f"> ⏱ Auto-delete: `{adel_txt}`\n"
            f"> 👑 Admins: {admin_lines}\n"
            f"> 📢 FSub channels/groups: {fsub_lines}\n\n"
            "Use the buttons below to manage settings."
        )
        kb = _kb([
            [build_button("➕ Add Admin", callback_data="fsp:addadmin"),
             build_button("➖ Remove Admin", callback_data="fsp:deladmin")],
            [build_button("🔄 Replace Admins", callback_data="fsp:setadmins")],
            [build_button("➕ Add FSub", callback_data="fsp:addfsub"),
             build_button("➖ Remove FSub", callback_data="fsp:delfsub")],
            [build_button("🔄 Replace FSub List", callback_data="fsp:setfsub"),
             build_button("🔀 FSub Join Mode", callback_data="fsp:modes")],
            [build_button("⏱ Auto-delete time", callback_data="fsp:autodel")],
            [build_button("🔄 Refresh", callback_data="fsp:refresh")],
        ])
        return text, kb


    @bot.on_message(filters.command("genlink"))
    async def primary_genlink_handler(client, message: Message):
        await handle_genlink_command(client, message)

    @bot.on_callback_query(filters.regex(r"^fsnav:"))
    async def main_fsnav_cb(client, callback: CallbackQuery):
        await _handle_fsnav_callback(client, callback)

    @bot.on_callback_query(filters.regex(r"^fsub:check(?::(.+))?$"))
    async def fsub_try_again_callback(client, callback: CallbackQuery):
        """Try Again after joining force-sub channels."""
        user = callback.from_user
        if not user or user.is_bot:
            return
        code = (callback.matches[0].group(1) or "").strip() if getattr(callback, "matches", None) else ""
        ok, invite_rows, body = await check_fsub_status(client, user.id, payload_code=code or None)
        if ok:
            try:
                await callback.answer("✅ Verified!", show_alert=False)
            except Exception:
                pass
            if code and not _is_duplicate_fs_delivery(user.id, code):
                file_data = await _fs_get_file_cached(code)
                if file_data:
                    try:
                        await callback.message.edit_text("✅ **Verified!** Sending your file…")
                    except Exception:
                        pass
                    try:
                        await deliver_filestore_file(client, user.id, file_data, callback.message)
                        await _send_autodelete_notice(client, user.id, callback.message)
                        await record_filestore_user(user, delivered=True)
                        return
                    except Exception as e:
                        await callback.message.reply(f"❌ Delivery failed: `{e}`")
                        return
            try:
                await callback.message.edit_text(
                    "✅ **Access granted**\n\n"
                    "> You joined all required channels.\n"
                    "> Send /start or open your download link again."
                )
            except Exception:
                await callback.message.reply(
                    "✅ **Access granted**\n\n"
                    "> You joined all required channels.\n"
                    "> Send /start or open your download link again."
                )
            return
        try:
            _alert_txt = "⛔ You are banned from a required channel. Access is blocked." if is_banned_fsub_result(body, invite_rows) else "Please join all required channels first, then tap Try Again."
            await callback.answer(_alert_txt, show_alert=True)
        except Exception:
            pass
        try:
            await callback.message.edit_text(
                body,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )
        except Exception:
            await callback.message.reply(
                body,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )


    async def _autoupdate_panel_text_kb():
        from app.utils.autoupdate import get_autoupdate_config
        cfg = await get_autoupdate_config()
        enabled = cfg["enabled"]
        channels = cfg["channels"]
        s_img = cfg.get("series_image_mode", "landscape")
        m_img = cfg.get("movie_image_mode", "landscape")
        st_txt = "✅ Enabled" if enabled else "❌ Disabled"
        if channels:
            ch_lines = "\n".join(
                f"• <b>{html.escape(str(c['title']))}</b> (<code>{c['chat_id']}</code>)"
                + (f" @{html.escape(str(c['username']))}" if c.get("username") else "")
                for c in channels
            )
        else:
            ch_lines = "<i>(No channels added yet)</i>"
        text = (
            "📣 <b>Auto-Update Channel Settings</b>\n\n"
            f"<b>Status:</b> {st_txt}\n"
            f"<b>Series Image:</b> {s_img.title()} · <b>Movies Image:</b> {m_img.title()}\n"
            f"<b>Channels ({len(channels)}):</b>\n{ch_lines}\n\n"
            "<i>When enabled, creating or updating groups/pages on the website automatically posts the formatted update to all added channels.</i>"
        )
        toggle_btn = build_button(
            "❌ Disable" if enabled else "✅ Enable",
            callback_data="autoub:toggle",
        )
        rows = [
            [toggle_btn, build_button("➕ Add Channel", callback_data="autoub:add")],
            [
                build_button(f"📺 Series: {s_img.title()}", callback_data="autoub:img_series"),
                build_button(f"🎬 Movies: {m_img.title()}", callback_data="autoub:img_movie"),
            ],
        ]
        if channels:
            rows.append([
                build_button("🔄 Replace Channel", callback_data="autoub:replace"),
                build_button("➖ Remove Channel", callback_data="autoub:remove"),
            ])
        rows.append([build_button("🔄 Refresh", callback_data="autoub:refresh")])
        return text, _kb(rows)

    async def _handle_autoupdate_text_input(client, message: Message, user):
        from app.utils.autoupdate import get_autoupdate_config, save_autoupdate_config, verify_channel_post_permission
        state = _awaiting_autoupdate.pop(user.id, None)
        if not state:
            return
        raw = (message.text or "").strip()
        if raw.lower() in ("/cancel", "cancel"):
            return await message.reply("Cancelled.")

        fwd_chat = getattr(message, "forward_from_chat", None)
        chat_ref = None
        if fwd_chat and getattr(fwd_chat, "id", None):
            chat_ref = int(fwd_chat.id)
        else:
            tok = raw.split()[0].strip() if raw else ""
            if "t.me/" in tok:
                part = tok.split("t.me/", 1)[1].split("/", 1)[0].split("?", 1)[0]
                if part and not part.startswith("+"):
                    tok = "@" + part.lstrip("@")
            if tok.lstrip("-").isdigit():
                chat_ref = int(tok)
            elif tok:
                chat_ref = tok if tok.startswith("@") else ("@" + tok)

        if not chat_ref:
            return await message.reply("❌ Invalid channel. Send `@username`, `-100...` ID, `https://t.me/...`, or forward a message from the channel.")

        status = await message.reply("🔍 Checking bot permissions in channel…")
        ok, info, err = await verify_channel_post_permission(client, chat_ref)
        if not ok or not info:
            return await status.edit_text(f"❌ <b>Cannot add channel</b>\n\n{err}", parse_mode=ParseMode.HTML)

        cfg = await get_autoupdate_config()
        channels = list(cfg["channels"])
        action = state.get("action")
        if action == "replace":
            target_cid = state.get("target_cid")
            channels = [c for c in channels if c["chat_id"] != target_cid and c["chat_id"] != info["chat_id"]]
            channels.append(info)
        else:
            if not any(c["chat_id"] == info["chat_id"] for c in channels):
                channels.append(info)

        await save_autoupdate_config(cfg["enabled"], channels)
        text, kb = await _autoupdate_panel_text_kb()
        await status.edit_text(
            f"✅ <b>Saved channel:</b> {html.escape(info['title'])} (<code>{info['chat_id']}</code>)\n\n" + text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )


    async def _handle_languages_text_input(client, message: Message, user):
        state = _awaiting_languages.pop(user.id, None)
        if not state:
            return
        raw = (message.text or "").strip()
        if not raw or raw.lower() in ("/cancel", "cancel"):
            return await message.reply("Cancelled language update.")
        step = state.get("step")
        if step == "page":
            slug = _extract_page_slug_from_ref(raw)
            page = await db.catalog_pages.find_one({"slug": slug}) if slug else None
            if not page:
                _awaiting_languages[user.id] = state
                return await message.reply("❌ Page not found. Send a valid `/title/<slug>` URL or slug (or /cancel):")
            _awaiting_languages[user.id] = {"step": "langs", "slug": slug, "title": page.get("title") or slug}
            cur = ", ".join(page.get("languages") or []) or "Multi Audio (default)"
            return await message.reply(
                f"🌐 <b>Set Languages for {html.escape(str(page.get('title') or slug))}</b>\n\n"
                f"• Current: <code>{html.escape(cur)}</code>\n\n"
                "Send languages separated by commas (e.g. <code>telugu, tel, hi, english</code>).\n"
                "Send <code>clear</code> to reset to Multi Audio, or /cancel to abort.",
                parse_mode=ParseMode.HTML,
            )
        if step == "langs":
            slug = state.get("slug") or ""
            title = state.get("title") or slug
            if raw.lower() in ("clear", "reset", "off", "none"):
                await db.catalog_pages.update_one(
                    {"slug": slug},
                    {"$unset": {"languages": ""}, "$set": {"updated_at": datetime.datetime.utcnow()}},
                )
                return await message.reply(
                    f"✅ Languages cleared for <b>{html.escape(str(title))}</b> (reverted to Multi Audio).",
                    parse_mode=ParseMode.HTML,
                )
            langs = _parse_languages_input(raw)
            if not langs:
                _awaiting_languages[user.id] = state
                return await message.reply("❌ Please send at least one language (comma-separated, e.g. `Telugu, Hindi`).")
            await db.catalog_pages.update_one(
                {"slug": slug},
                {"$set": {"languages": langs, "updated_at": datetime.datetime.utcnow()}},
            )
            return await message.reply(
                f"✅ <b>Languages saved for {html.escape(str(title))}</b>\n\n"
                f"🌐 <code>{html.escape(', '.join(langs))}</code>\n\n"
                "These languages will now appear on the Watch page, Title page, and Auto-Update posts.",
                parse_mode=ParseMode.HTML,
            )

    @bot.on_message(filters.command("languages") & filters.private)
    async def languages_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        args = (message.text or "").split(maxsplit=1)
        ref = args[1].strip() if len(args) > 1 else ""
        if not ref and message.reply_to_message:
            rep = message.reply_to_message
            ref = (getattr(rep, "text", None) or getattr(rep, "caption", None) or "").strip()
        if not ref:
            _awaiting_languages[user.id] = {"step": "page"}
            return await message.reply(
                "🌐 <b>Configure Page Languages</b>\n\n"
                "Send the website page link (e.g. <code>https://.../title/slug</code>) or page slug now (or /cancel):",
                parse_mode=ParseMode.HTML,
            )
        slug = _extract_page_slug_from_ref(ref)
        page = await db.catalog_pages.find_one({"slug": slug}) if slug else None
        if not page:
            return await message.reply("❌ Page not found. Check the `/title/<slug>` link and try again.")
        _awaiting_languages[user.id] = {"step": "langs", "slug": slug, "title": page.get("title") or slug}
        cur = ", ".join(page.get("languages") or []) or "Multi Audio (default)"
        await message.reply(
            f"🌐 <b>Set Languages for {html.escape(str(page.get('title') or slug))}</b>\n\n"
            f"• Current: <code>{html.escape(cur)}</code>\n\n"
            "Send languages separated by commas (e.g. <code>telugu, hindi, english</code> or <code>tel, tam, hi</code>).\n"
            "Send <code>clear</code> to reset to Multi Audio, or /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )

    
    @bot.on_message(filters.command(["ubdate", "update"]) & filters.private)
    async def ubdate_manual_cmd(client, message: Message):
        """Manually post an existing catalog page (with all existing groups & auto-detected audio) to /autoubdate channels."""
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")

        raw = (message.text or "").strip()
        parts = raw.split(maxsplit=1)
        ref = parts[1].strip() if len(parts) > 1 else ""
        if not ref and message.reply_to_message:
            ref = (getattr(message.reply_to_message, "text", None) or getattr(message.reply_to_message, "caption", None) or "").strip()
        if not ref:
            return await message.reply(
                "📢 <b>Manual Channel Update</b>\n\n"
                "Usage: <code>/ubdate https://yoursite.com/title/slug</code> or <code>/ubdate slug</code>\n"
                "<i>You can also reply to a message containing the page link with</i> <code>/ubdate</code>.",
                parse_mode=ParseMode.HTML,
            )

        slug = _extract_page_slug_from_ref(ref)
        page_doc = await db.catalog_pages.find_one({"slug": slug}, {"_id": 0}) if slug else None
        if not page_doc:
            return await message.reply(f"❌ Page not found for <code>{html.escape(slug or ref)}</code>.", parse_mode=ParseMode.HTML)

        from app.utils.autoupdate import get_autoupdate_config, broadcast_autoupdate
        cfg = await get_autoupdate_config()
        if not cfg.get("channels"):
            return await message.reply(
                "⚠️ <b>No channels configured in /autoubdate!</b>\nAdd a channel in /autoubdate first.",
                reply_markup=_kb([[build_button("📢 Open /autoubdate", callback_data="autoub:refresh", style="primary")]]),
                parse_mode=ParseMode.HTML,
            )

        status = await message.reply(f"📤 Posting <b>{html.escape(str(page_doc.get('title') or slug))}</b> to configured channels…", parse_mode=ParseMode.HTML)
        sent = await broadcast_autoupdate(page_doc, client=client, force=True)
        if sent > 0:
            return await status.edit_text(
                f"✅ <b>Manual update posted!</b>\n\n"
                f"• <b>Page:</b> {html.escape(str(page_doc.get('title') or slug))}\n"
                f"• <b>Channels Sent:</b> <code>{sent}/{len(cfg['channels'])}</code>",
                parse_mode=ParseMode.HTML,
            )
        return await status.edit_text(
            "❌ <b>Could not post to any configured channel.</b>\nCheck bot admin/post permissions in /autoubdate.",
            parse_mode=ParseMode.HTML,
        )


    @bot.on_message(filters.command(["autoubdate", "autoupdate"]) & filters.private)
    async def autoubdate_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        await refresh_runtime_admin_cache()
        if not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        _awaiting_autoupdate.pop(user.id, None)
        text, kb = await _autoupdate_panel_text_kb()
        await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)

    @bot.on_callback_query(filters.regex(r"^autoub:"))
    async def autoubdate_callback(client, callback: CallbackQuery):
        from app.utils.autoupdate import get_autoupdate_config, save_autoupdate_config
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)
        action = (callback.data or "").split(":", 1)[-1]
        cfg = await get_autoupdate_config()

        if action == "refresh":
            text, kb = await _autoupdate_panel_text_kb()
            try:
                await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            return await callback.answer("Refreshed")

        if action == "toggle":
            new_enabled = not cfg["enabled"]
            await save_autoupdate_config(new_enabled, cfg["channels"])
            text, kb = await _autoupdate_panel_text_kb()
            try:
                await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            return await callback.answer("Enabled" if new_enabled else "Disabled")

        if action in ("img_series", "img_movie"):
            cur_s = cfg.get("series_image_mode", "landscape")
            cur_m = cfg.get("movie_image_mode", "landscape")
            if action == "img_series":
                cur_s = "portrait" if cur_s == "landscape" else "landscape"
            else:
                cur_m = "portrait" if cur_m == "landscape" else "landscape"
            await save_autoupdate_config(cfg["enabled"], cfg["channels"], series_image_mode=cur_s, movie_image_mode=cur_m)
            text, kb = await _autoupdate_panel_text_kb()
            try:
                await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            return await callback.answer(f"Updated to {(cur_s if action == 'img_series' else cur_m).title()}")

        if action == "add":
            _awaiting_autoupdate[user.id] = {"action": "add"}
            await callback.answer()
            return await callback.message.reply(
                "➕ <b>Add Auto-Update Channel</b>\n\n"
                "Send the channel <code>@username</code>, <code>-100...</code> ID, <code>https://t.me/...</code> link, or <b>forward any message</b> from that channel.\n"
                "<i>Bot must be an admin with Post Messages permission. Send /cancel to abort.</i>",
                parse_mode=ParseMode.HTML,
            )

        if action == "remove":
            if not cfg["channels"]:
                return await callback.answer("No channels to remove", show_alert=True)
            rows = [
                [build_button(f"🗑 {c['title']} ({c['chat_id']})", callback_data=f"autoub:del:{c['chat_id']}")]
                for c in cfg["channels"]
            ]
            rows.append([build_button("⬅️ Back", callback_data="autoub:refresh")])
            await callback.answer()
            return await callback.message.edit_text(
                "➖ <b>Select a channel to remove:</b>",
                reply_markup=_kb(rows),
                parse_mode=ParseMode.HTML,
            )

        if action.startswith("del:"):
            cid = int(action.split(":", 1)[1])
            channels = [c for c in cfg["channels"] if c["chat_id"] != cid]
            await save_autoupdate_config(cfg["enabled"], channels)
            text, kb = await _autoupdate_panel_text_kb()
            await callback.answer("Channel removed")
            return await callback.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)

        if action == "replace":
            if not cfg["channels"]:
                return await callback.answer("No channels to replace", show_alert=True)
            rows = [
                [build_button(f"🔄 {c['title']} ({c['chat_id']})", callback_data=f"autoub:rep:{c['chat_id']}")]
                for c in cfg["channels"]
            ]
            rows.append([build_button("⬅️ Back", callback_data="autoub:refresh")])
            await callback.answer()
            return await callback.message.edit_text(
                "🔄 <b>Select a channel to replace:</b>",
                reply_markup=_kb(rows),
                parse_mode=ParseMode.HTML,
            )

        if action.startswith("rep:"):
            cid = int(action.split(":", 1)[1])
            _awaiting_autoupdate[user.id] = {"action": "replace", "target_cid": cid}
            await callback.answer()
            return await callback.message.reply(
                f"🔄 Send the new channel <code>@username</code>, <code>-100...</code> ID, or forward a message to replace <code>{cid}</code>.",
                parse_mode=ParseMode.HTML,
            )

    async def _fspanel_modes_view() -> tuple[str, InlineKeyboardMarkup]:
        from app.utils.fsub import get_all_fsub_channel_ids, get_fsub_modes
        channels = await get_all_fsub_channel_ids()
        modes = await get_fsub_modes()
        if not channels:
            text = (
                "🔀 **FSub Join Mode**\n\n"
                "No Force-Subscribe channels are configured yet.\n"
                "Add a channel first from the FileStore Panel."
            )
            return text, _kb([[build_button("⬅️ Back", callback_data="fsp:refresh")]])
        lines = [
            "🔀 **FSub Join Mode** (Private Channels)\n",
            "Tap any channel below to toggle between:",
            "• **Direct Join** — Users join directly (must be a member).",
            "• **Request to Join** — Users send a join request via a request invite link.",
            "",
        ]
        rows = []
        for cid in channels:
            mode = modes.get(str(cid), "direct")
            badge = "📩 Request" if mode == "request" else "📢 Direct"
            lines.append(f"• `{cid}` — **{badge}**")
            rows.append([build_button(f"{badge} · {cid}"[:60], callback_data=f"fsp:togglemode:{cid}")])
        rows.append([build_button("⬅️ Back", callback_data="fsp:refresh")])
        return "\n".join(lines), _kb(rows)

    @bot.on_message(filters.command("fspanel") & filters.private)
    async def fspanel_handler(client, message: Message):
        """FileStore management panel: admins, fsub, auto-delete (admin only)."""
        user = message.from_user
        if not user or user.is_bot:
            return
        await refresh_runtime_admin_cache()
        if not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        text, kb = await _fspanel_home_text()
        await message.reply(text, reply_markup=kb)

    @bot.on_chat_join_request()
    async def fsub_join_request_handler(client, join_request):
        """Record pending join requests for request-mode Force-Subscribe channels."""
        try:
            chat = getattr(join_request, "chat", None)
            from_user = getattr(join_request, "from_user", None)
            if chat and from_user and not getattr(from_user, "is_bot", False):
                await record_fsub_join_request(int(chat.id), int(from_user.id))
        except Exception as _jr_err:
            logger.debug("fsub_join_request_handler error: %s", _jr_err)

    @bot.on_callback_query(filters.regex(r"^fsp:"))
    async def fspanel_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user:
            return
        await refresh_runtime_admin_cache()
        if not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)
        data = (callback.data or "").split(":", 1)[-1]
        if data in ("refresh", "open"):
            text, kb = await _fspanel_home_text()
            try:
                if data == "open":
                    await callback.message.reply(text, reply_markup=kb)
                else:
                    await callback.message.edit_text(text, reply_markup=kb)
            except Exception:
                await callback.message.reply(text, reply_markup=kb)
            return await callback.answer("FileStore panel" if data == "open" else "Refreshed")
        prompts = {
            "addadmin": ("Send the **user ID** to add as admin (numbers only).", "addadmin"),
            "deladmin": ("Send the **user ID** to remove from admins.", "deladmin"),
            "setadmins": ("Send admin user IDs separated by comma or space (replaces runtime list).\nOwner is always kept.", "setadmins"),
            "addfsub": ("Send a channel/group ID, @username, or t.me link for force-subscribe. Bot must be admin there.", "addfsub"),
            "delfsub": ("Send the **channel/group ID** to remove from FSub.", "delfsub"),
            "setfsub": ("Send channel/group IDs, @usernames, or t.me links separated by comma or space (replaces runtime FSub list).", "setfsub"),
            "autodel": ("Send auto-delete time for FileStore deliveries:\n`5m` · `10m` · `1h` · `300` (seconds) · `off`", "autodel"),
        }
        if data == "modes":
            text, kb = await _fspanel_modes_view()
            try:
                await callback.message.edit_text(text, reply_markup=kb)
            except Exception:
                await callback.message.reply(text, reply_markup=kb)
            return await callback.answer("FSub Join Modes")
        if data.startswith("togglemode:"):
            cid_str = data.split(":", 1)[1].strip()
            modes_now = await get_fsub_modes()
            next_mode = "direct" if modes_now.get(cid_str, "direct") == "request" else "request"
            await set_fsub_channel_mode(cid_str, next_mode)
            label = "Request to Join" if next_mode == "request" else "Direct Join"
            text, kb = await _fspanel_modes_view()
            try:
                await callback.message.edit_text(text, reply_markup=kb)
            except Exception:
                await callback.message.reply(text, reply_markup=kb)
            return await callback.answer(f"Switched {cid_str} to {label}", show_alert=True)
        if data not in prompts:
            return await callback.answer("Unknown action", show_alert=True)
        prompt, state = prompts[data]
        _awaiting_fspanel[user.id] = state
        await callback.answer()
        await callback.message.reply(f"✏️ {prompt}\n\nSend /cancel to abort.", reply_markup=_kb([[build_button("⬅️ Back", callback_data="fsp:refresh")]]))

    # IMPORTANT: exclude every command that has its own handler registered later.
    # Overlapping filters on the same group mean only the first matching handler runs
    # (see comment near telegram_message_link_handler). Without excluding "batch" etc.,
    # those commands were swallowed here with a silent return.
    @bot.on_message(
        filters.private
        & filters.text
        & ~filters.regex(r"^/(?!cancel\b)")
    )
    async def fspanel_text_input(client, message: Message):
        """Decorator entry — delegates to helper so main text handler can also call it."""
        return await _handle_fspanel_text_input(client, message)

    async def _handle_fspanel_text_input(client, message: Message, user=None):
        """Process pending /fspanel text input (add/remove fsub, admins, autodel)."""
        user = user or message.from_user
        if not user or user.id not in _awaiting_fspanel:
            return
        if not _is_admin_user(user.id):
            _awaiting_fspanel.pop(user.id, None)
            return
        state = _awaiting_fspanel.pop(user.id, None)
        raw = (message.text or "").strip()
        if raw.lower() in ("/cancel", "cancel"):
            return await message.reply("Cancelled. FSpanel input cleared.")
        if not raw:
            _awaiting_fspanel[user.id] = state
            return await message.reply("Empty input. Please send a value or /cancel to abort.")

        runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
        now = datetime.datetime.utcnow()

        def parse_ids(s: str) -> list[int]:
            out = []
            for part in re.split(r"[\s,;]+", s.strip()):
                part = part.strip()
                if part and re.fullmatch(r"-?\d+", part):
                    out.append(int(part))
            return out

        def parse_fsub_refs(s: str):
            out = []
            for part in re.split(r"[\s,;]+", s.strip()):
                ref = _normalize_fsub_ref(part)
                if ref is not None:
                    out.append(ref)
            return out

        if state == "addadmin":
            ids = parse_ids(raw)
            if not ids:
                _awaiting_fspanel[user.id] = state
                return await message.reply("❌ Send a valid numeric user ID, or /cancel.")
            cur = list(runtime.get("runtime_admins") or [])
            for i in ids:
                if i not in cur:
                    cur.append(i)
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"runtime_admins": cur, "updated_at": now}},
                upsert=True,
            )
            await refresh_runtime_admin_cache()
            return await message.reply(f"✅ Added admin(s): {', '.join(str(i) for i in ids)}")

        if state == "deladmin":
            ids = set(parse_ids(raw))
            if not ids:
                _awaiting_fspanel[user.id] = state
                return await message.reply("❌ Send a valid numeric user ID, or /cancel.")
            if settings.OWNER_ID in ids:
                return await message.reply("❌ Cannot remove the owner.")
            cur = [i for i in (runtime.get("runtime_admins") or []) if int(i) not in ids]
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"runtime_admins": cur, "updated_at": now}},
                upsert=True,
            )
            await refresh_runtime_admin_cache()
            return await message.reply(f"✅ Removed admin(s): {', '.join(str(i) for i in ids)}")

        if state == "setadmins":
            ids = parse_ids(raw)
            # keep owner always
            cleaned = []
            seen = set()
            for i in ids:
                if i == settings.OWNER_ID:
                    continue
                if i not in seen:
                    cleaned.append(i)
                    seen.add(i)
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"runtime_admins": cleaned, "updated_at": now}},
                upsert=True,
            )
            await refresh_runtime_admin_cache()
            return await message.reply(f"✅ Runtime admins replaced ({len(cleaned)} + owner).")

        if state == "addfsub":
            ids = list(dict.fromkeys(parse_fsub_refs(raw)))
            if not ids:
                _awaiting_fspanel[user.id] = state
                return await message.reply("❌ Invalid chat reference. Send -100… ID, @username, or t.me link, or /cancel.")
            verified = []
            failures = []
            me = await client.get_me()
            for chat_ref in ids:
                try:
                    chat = await client.get_chat(chat_ref)
                    member = await client.get_chat_member(chat.id, me.id)
                    status = str(getattr(member.status, 'value', member.status)).lower()
                    if status not in ('administrator', 'owner', 'creator', 'chatmemberstatus.administrator', 'chatmemberstatus.owner'):
                        failures.append(f"{chat_ref}: bot is not an administrator")
                        continue
                    verified.append(int(chat.id))
                except Exception as exc:
                    failures.append(f"{chat_ref}: {type(exc).__name__} — check the ID and bot access")
            if not verified:
                _awaiting_fspanel[user.id] = state
                return await message.reply("❌ No FSub chats were saved.\n" + "\n".join(failures[:8]) + "\nSend a corrected value or /cancel.")
            cur = [int(x) for x in (runtime.get("runtime_fsub") or []) if str(x).lstrip('-').isdigit()]
            for chat_id in verified:
                if chat_id not in cur:
                    cur.append(chat_id)
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"runtime_fsub": cur, "updated_at": now}},
                upsert=True,
            )
            msg = f"✅ FSub saved and verified: {', '.join(str(i) for i in verified)}"
            if failures:
                msg += "\n\n⚠️ Not added:\n" + "\n".join(failures[:8])
            return await message.reply(msg)

        if state == "delfsub":
            refs = list(dict.fromkeys(parse_fsub_refs(raw)))
            ids = set()
            for ref in refs:
                try:
                    chat = await client.get_chat(ref)
                    ids.add(int(chat.id))
                except Exception:
                    try: ids.add(int(ref))
                    except Exception: pass
            if not ids:
                return await message.reply("❌ Could not resolve that chat. Send its ID, @username, or t.me link.")
            cur = [i for i in (runtime.get("runtime_fsub") or []) if int(i) not in ids]
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"runtime_fsub": cur, "updated_at": now}},
                upsert=True,
            )
            return await message.reply(f"✅ FSub removed: {', '.join(str(i) for i in ids)}")

        if state == "setfsub":
            ids = list(dict.fromkeys(parse_fsub_refs(raw)))
            if not ids and raw.strip().lower() not in ("clear", "none", "off", "disable"):
                return await message.reply("❌ No valid channel references found. Send IDs, @usernames, or t.me links; use `clear` to remove all.")
            cleaned = []
            failures = []
            me = await client.get_me() if ids else None
            for chat_ref in ids:
                try:
                    chat = await client.get_chat(chat_ref)
                    member = await client.get_chat_member(chat.id, me.id)
                    status = str(getattr(member.status, 'value', member.status)).lower()
                    if status not in ('administrator', 'owner', 'creator', 'chatmemberstatus.administrator', 'chatmemberstatus.owner'):
                        failures.append(f"{chat_ref}: bot is not an administrator")
                        continue
                    cleaned.append(int(chat.id))
                except Exception as exc:
                    failures.append(f"{chat_ref}: {type(exc).__name__} — check ID and bot access")
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"runtime_fsub": list(dict.fromkeys(cleaned)), "updated_at": now}},
                upsert=True,
            )
            msg = f"✅ FSub list replaced ({len(set(cleaned))} verified chats)."
            if failures:
                msg += "\n\n⚠️ Skipped:\n" + "\n".join(failures[:8])
            return await message.reply(msg)

        if state == "autodel":
            v = raw.lower().strip()
            if v in ("off", "0", "disable", "none"):
                seconds = 0
            else:
                m = re.match(r"^(\d+)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?$", v)
                if not m:
                    return await message.reply("❌ Invalid time. Examples: `5m`, `10m`, `1h`, `300`, `off`")
                num = int(m.group(1))
                unit = (m.group(2) or "s").lower()
                if unit.startswith("h"):
                    seconds = num * 3600
                elif unit.startswith("m"):
                    seconds = num * 60
                else:
                    seconds = num
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"filestore_auto_delete_seconds": seconds, "updated_at": now}},
                upsert=True,
            )
            if seconds <= 0:
                return await message.reply("✅ FileStore auto-delete **disabled**.")
            return await message.reply(f"✅ FileStore auto-delete set to **{seconds} seconds**.")

    
    def _build_traffic_keyboard(current_page: int):
        from app.analytics import TRAFFIC_TOTAL_PAGES
        p = max(1, min(TRAFFIC_TOTAL_PAGES, int(current_page or 1)))
        prev_p = TRAFFIC_TOTAL_PAGES if p <= 1 else p - 1
        next_p = 1 if p >= TRAFFIC_TOTAL_PAGES else p + 1
        return _kb([
            [
                build_button("• Overview •" if p == 1 else "Overview", callback_data="traffic:1", style="success" if p == 1 else "primary"),
                build_button("• Traffic •" if p == 2 else "Traffic", callback_data="traffic:2", style="success" if p == 2 else "primary"),
            ],
            [
                build_button("• System •" if p == 3 else "System", callback_data="traffic:3", style="success" if p == 3 else "primary"),
                build_button("• Database •" if p == 4 else "Database", callback_data="traffic:4", style="success" if p == 4 else "primary"),
            ],
            [
                build_button("◀ Prev", callback_data=f"traffic:{prev_p}", style="primary"),
                build_button(f"{p}/{TRAFFIC_TOTAL_PAGES}", callback_data=f"traffic:{p}", style="primary"),
                build_button("Next ▶", callback_data=f"traffic:{next_p}", style="primary"),
            ],
            [
                build_button("🔄 Refresh", callback_data=f"traffic:{p}:refresh", style="success"),
            ],
        ])

    @bot.on_message(filters.command("traffic"))
    async def traffic_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            if message.chat and message.chat.type == enums.ChatType.PRIVATE:
                await message.reply("⛔ <b>Access Denied:</b> This command is restricted to authorized administrators.", parse_mode=ParseMode.HTML)
            return
        from app.analytics import collect_traffic_snapshot, render_traffic_page
        status_msg = await message.reply("⏳ <i>Collecting real-time traffic, system &amp; database statistics...</i>", parse_mode=ParseMode.HTML)
        try:
            snap = await collect_traffic_snapshot(db, active_clients=len(session_manager.get_all_clients()))
            text, p = render_traffic_page(snap, page=1)
            await status_msg.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=_build_traffic_keyboard(p))
        except Exception as exc:
            logger.exception("/traffic failed")
            await status_msg.edit_text(f"❌ <b>Failed to load traffic statistics:</b> <code>{html.escape(str(exc)[:200])}</code>", parse_mode=ParseMode.HTML)

    @bot.on_callback_query(filters.regex(r"^traffic:([1-4])(?::refresh)?$"))
    async def traffic_callback_handler(client, query: CallbackQuery):
        user = query.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            await query.answer("⛔ Administrators only.", show_alert=True)
            return
        page = int(query.matches[0].group(1))
        from app.analytics import collect_traffic_snapshot, render_traffic_page
        await query.answer("Refreshing..." if "refresh" in (query.data or "") else f"Page {page}")
        try:
            snap = await collect_traffic_snapshot(db, active_clients=len(session_manager.get_all_clients()))
            text, p = render_traffic_page(snap, page=page)
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=_build_traffic_keyboard(p))
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" not in str(exc).upper():
                logger.warning("traffic callback error: %s", exc)

    def _resolve_latest_apk_path(configured_path: str = "") -> tuple[str | None, str]:
        """Locate and validate the latest readable APK file from configured release/build paths."""
        import glob as _glob
        candidates: list[str] = []
        if configured_path:
            candidates.append(configured_path.strip())
        env_apk = (os.environ.get("APK_PATH") or getattr(settings, "APK_PATH", "") or "").strip()
        if env_apk:
            candidates.append(env_apk)

        # Standard release/build directories
        search_dirs = [
            "/app/releases",
            "/app/apk",
            str(Path.cwd() / "releases"),
            str(Path.cwd() / "apk"),
            str(Path.cwd() / "build" / "outputs" / "apk" / "release"),
        ]
        found_files: list[str] = []
        for c in candidates:
            if c.startswith(("http://", "https://")):
                continue
            p = Path(c).expanduser()
            if p.is_file():
                found_files.append(str(p.resolve()))
            elif p.is_dir():
                for f in _glob.glob(str(p / "*.apk")):
                    if Path(f).is_file():
                        found_files.append(str(Path(f).resolve()))

        if not found_files:
            for d in search_dirs:
                pd = Path(d)
                if pd.is_dir():
                    for f in _glob.glob(str(pd / "*.apk")):
                        if Path(f).is_file():
                            found_files.append(str(Path(f).resolve()))

        if not found_files:
            return None, "No built .apk file found in releases/ or the configured APK_PATH/APK_URL location."

        # Pick newest valid APK by modification time
        unique_files = sorted(set(found_files), key=lambda x: os.path.getmtime(x), reverse=True)
        for fp in unique_files:
            if not fp.lower().endswith(".apk"):
                continue
            if not os.access(fp, os.R_OK):
                continue
            try:
                sz = os.path.getsize(fp)
                if sz <= 1024:
                    continue
                with open(fp, "rb") as fh:
                    magic = fh.read(4)
                if magic[:2] != b"PK":
                    continue
                return fp, ""
            except Exception:
                continue
        return None, "Found candidate APK file(s), but none were valid readable APK archives."

    @bot.on_message(filters.command("apk"))
    async def apk_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            if message.chat and message.chat.type == enums.ChatType.PRIVATE:
                await message.reply("⛔ <b>Access Denied:</b> Only authorized administrators can use /apk.", parse_mode=ParseMode.HTML)
            return

        status_msg = await message.reply("🔍 <i>Preparing the latest app APK to send...</i>", parse_mode=ParseMode.HTML)
        try:
            rt = await db.site_settings.find_one({"_id": "runtime"}) or {}
        except Exception:
            rt = {}
        cfg_path = str(rt.get("apk_path") or "").strip()
        cfg_url = str(rt.get("apk_url") or os.environ.get("APK_URL") or getattr(settings, "APK_URL", "") or "").strip()

        # 1. Check configured path / standard release directories for an existing valid APK
        apk_path, err = _resolve_latest_apk_path(cfg_path)

        # 2. If no pre-built APK exists, try automatic local build script if Android build tools exist
        if not apk_path:
            build_script = Path.cwd() / "scripts" / "build_apk.sh"
            has_builder = bool(shutil.which("bubblewrap") or (shutil.which("npx") and shutil.which("java") and os.environ.get("ANDROID_HOME")))
            if build_script.is_file() and has_builder:
                try:
                    live_url = (await get_active_website_url()) or getattr(settings, "WEBSITE_URL", "") or getattr(settings, "BASE_URL", "")
                    if live_url and live_url.startswith(("http://", "https://")):
                        await status_msg.edit_text("⚙️ <i>No pre-built APK found. Building latest app APK now...</i>", parse_mode=ParseMode.HTML)
                        proc = await asyncio.create_subprocess_exec(
                            "bash", str(build_script), str(live_url).rstrip("/"), str(getattr(settings, "BRANDING", "App")),
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        try:
                            await asyncio.wait_for(proc.communicate(), timeout=300.0)
                        except asyncio.TimeoutError:
                            proc.kill()
                            err = "Automatic APK build timed out after 5 minutes."
                        apk_path, _ = _resolve_latest_apk_path(cfg_path)
                except Exception as b_exc:
                    err = f"Automatic APK build failed: {type(b_exc).__name__}: {b_exc}"

        # 3. Send the local APK directly in Telegram
        if apk_path:
            import hashlib as _hashlib
            size_bytes = os.path.getsize(apk_path)
            size_mb = size_bytes / (1024 * 1024)
            max_tg_mb = 2000.0
            if size_mb > max_tg_mb:
                await status_msg.edit_text(
                    f"⚠️ <b>APK exceeds Telegram upload limit ({size_mb:.1f} MB &gt; {max_tg_mb:.0f} MB).</b>\n"
                    f"File: <code>{html.escape(os.path.basename(apk_path))}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            h = _hashlib.sha256()
            with open(apk_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    h.update(chunk)
            sha_short = h.hexdigest()[:16]
            mtime_str = datetime.datetime.fromtimestamp(os.path.getmtime(apk_path), tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            await status_msg.edit_text(f"📤 <i>Sending <b>{html.escape(os.path.basename(apk_path))}</b> ({size_mb:.2f} MB)...</i>", parse_mode=ParseMode.HTML)
            await message.reply_document(
                document=apk_path,
                file_name=os.path.basename(apk_path),
                caption=(
                    f"📱 <b>{html.escape(str(getattr(settings, 'BRANDING', 'App')))} APK</b>\n"
                    f"📦 <b>File:</b> <code>{html.escape(os.path.basename(apk_path))}</code>\n"
                    f"📏 <b>Size:</b> <code>{size_mb:.2f} MB</code>\n"
                    f"🔐 <b>SHA256:</b> <code>{sha_short}…</code>\n"
                    f"🕒 <b>Updated:</b> <code>{mtime_str}</code>"
                ),
                parse_mode=ParseMode.HTML,
            )
            await status_msg.delete()
            return

        # 4. If APK_URL is configured, download & send the real APK file directly in Telegram
        if cfg_url and cfg_url.startswith(("http://", "https://")):
            import tempfile as _tempfile
            from app.security import validate_external_media_url
            try:
                safe_url = validate_external_media_url(cfg_url)
            except Exception as sec_exc:
                await status_msg.edit_text(f"⛔ <b>Blocked APK URL:</b> <code>{html.escape(str(sec_exc))}</code>", parse_mode=ParseMode.HTML)
                return
            tmp_apk = None
            try:
                await status_msg.edit_text("⬇️ <i>Fetching latest APK to send...</i>", parse_mode=ParseMode.HTML)
                async with httpx.AsyncClient(follow_redirects=True, timeout=120.0) as hclient:
                    async with hclient.stream("GET", safe_url) as resp:
                        if resp.status_code >= 400:
                            await status_msg.edit_text(
                                f"❌ <b>APK download failed (HTTP {resp.status_code}).</b>",
                                parse_mode=ParseMode.HTML,
                            )
                            return
                        fd, tmp_apk = _tempfile.mkstemp(suffix=".apk")
                        total = 0
                        with os.fdopen(fd, "wb") as out_f:
                            async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                                out_f.write(chunk)
                                total += len(chunk)
                with open(tmp_apk, "rb") as fh:
                    if total <= 1024 or fh.read(2) != b"PK":
                        await status_msg.edit_text("❌ <b>Fetched file is not a valid APK archive.</b>", parse_mode=ParseMode.HTML)
                        return
                size_mb = total / (1024 * 1024)
                await message.reply_document(
                    document=tmp_apk,
                    file_name=os.path.basename(cfg_url.split("?")[0]) or "app-release.apk",
                    caption=(
                        f"📱 <b>{html.escape(str(getattr(settings, 'BRANDING', 'App')))} APK</b>\n"
                        f"📏 <b>Size:</b> <code>{size_mb:.2f} MB</code>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
                await status_msg.delete()
                return
            except Exception as exc:
                await status_msg.edit_text(
                    f"❌ <b>Failed to fetch APK:</b> <code>{html.escape(str(exc)[:220])}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
            finally:
                if tmp_apk and os.path.exists(tmp_apk):
                    try:
                        os.remove(tmp_apk)
                    except OSError:
                        pass

        # 5. Clear honest error when no APK file exists yet on the server
        await status_msg.edit_text(
            f"❌ <b>APK Not Available Yet</b>\n\n{html.escape(err)}\n\n"
            f"<i>Place your built <code>.apk</code> file inside <code>releases/</code> on the server "
            f"(or set <code>APK_PATH</code> / <code>APK_URL</code> in <code>.env</code>), "
            f"or build it once with:</i>\n"
            f"<code>bash scripts/build_apk.sh https://your-domain.com</code>",
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("stats"))
    async def stats_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return
        total_users = await users_col.count_documents({})
        fs_stats = await build_filestore_stats_text()
        await message.reply(
            f"📊 <b>System &amp; Bot Statistics</b>\n\n"
            f"👤 <b>Main Bot Users:</b> <code>{total_users}</code>\n"
            f"🤖 <b>Booster Clients:</b> <code>{len(session_manager.get_all_clients())}</code> (<code>{len(session_manager.helper_bots)}</code> helper bots)\n\n"
            + fs_stats,
            parse_mode=ParseMode.HTML,
        )

    @bot.on_message(filters.command("broadcast"))
    async def broadcast_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return
        if not message.reply_to_message:
            return await message.reply("⚠️ **Usage:** Please reply to a message to broadcast it.")
        users = await users_col.find().to_list(None)
        status = await message.reply(
            f"📢 **Broadcast Initiated...**\n\n> 🎯 **Target:** `{len(users)}` users"
        )
        done = failed = 0
        for u in users:
            try:
                await message.reply_to_message.copy(u["user_id"])
                done += 1
            except Exception:
                failed += 1
            if done % 20 == 0:
                await status.edit_text(
                    f"🔄 **Broadcast In Progress...**\n\n"
                    f"> ✅ **Sent:** `{done}`\n> ❌ **Failed:** `{failed}`"
                )
        await status.edit_text(
            f"🎉 **Broadcast Completed!**\n\n"
            f"> 👥 **Total Target:** `{len(users)}` users\n"
            f"> ✅ **Success:** `{done}`\n"
            f"> ❌ **Failed:** `{failed}`"
        )

    @bot.on_message(filters.command("ban"))
    async def ban_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return
        try:
            target = int((message.text or "").split()[1])
            await users_col.update_one({"user_id": target}, {"$set": {"is_banned": True}})
            await message.reply(
                f"🛡️ **User Banned**\n\n> User ID `{target}` has been banned from using the bot."
            )
        except Exception:
            await message.reply("⚠️ **Usage:** `/ban USER_ID`")

    @bot.on_message(filters.command("unban"))
    async def unban_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return
        try:
            target = int((message.text or "").split()[1])
            await users_col.update_one({"user_id": target}, {"$set": {"is_banned": False}})
            await message.reply(
                f"🛡️ **User Unbanned**\n\n> User ID `{target}` has been restored and unbanned."
            )
        except Exception:
            await message.reply("⚠️ **Usage:** `/unban USER_ID`")

    @bot.on_message(filters.command("autodel"))
    async def autodel_handler(client, message: Message):
        user = message.from_user
        if not user or user.is_bot or not _is_admin_user(user.id):
            return
        try:
            args = (message.text or "").split()
            if len(args) < 2:
                return await message.reply("⚠️ **Usage:** `/autodel 24h` or `/autodel off`")
            val = args[1].lower().strip()
            if val in ("off", "0", "disable"):
                secs = 0
                desc = "Auto-delete feature has been disabled."
            else:
                m_dur = re.fullmatch(r"(\d+)([smhd]?)", val)
                if not m_dur:
                    return await message.reply("⚠️ **Usage:** `/autodel 5m`, `/autodel 30s`, `/autodel 1h`, or `/autodel off`")
                num = int(m_dur.group(1))
                unit = m_dur.group(2) or "h"
                secs = num * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
                desc = f"FileStore auto-delete set to `{secs}` seconds ({val})."
            await db.site_settings.update_one(
                {"_id": "runtime"},
                {"$set": {"filestore_auto_delete_seconds": secs, "updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
            await message.reply(f"⏳ **Auto-Delete Configured**\n\n> {desc}")
        except Exception:
            await message.reply("⚠️ **Usage:** `/autodel 24h` or `/autodel off`")


    @bot.on_message(filters.command("del") & filters.private)
    async def delete_catalog_page_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")

        args = (message.text or "").split(maxsplit=1)
        target = args[1].strip() if len(args) > 1 else ""
        if not target:
            return await message.reply(
                "🗑️ **Delete website page**\n\n"
                "Usage:\n"
                "• `/del https://your-site/title/page-slug`\n"
                "• `/del page-slug`\n"
                "• `/del Exact Page Title`\n\n"
                "The matching page is deleted immediately, without a confirmation step. "
                "Only an exact title or slug match is accepted."
            )

        # Accept a title slug, /title/slug URL, or exact page title. Never use fuzzy
        # matching for destructive actions; ambiguous or partial names are rejected.
        slug = None
        url_match = re.search(r"/title/([A-Za-z0-9][A-Za-z0-9_-]{0,500})", target, re.I)
        if url_match:
            slug = url_match.group(1).lower()
        else:
            candidate = target.strip().strip("/").split("?", 1)[0].split("#", 1)[0]
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,500}", candidate):
                slug = candidate.lower()

        page = None
        if slug:
            page = await db.catalog_pages.find_one({"slug": slug})
        if page is None:
            # Exact, case-insensitive title lookup (escaped to prevent regex injection).
            safe_title = re.escape(target[:180])
            matches = await db.catalog_pages.find(
                {"title": {"$regex": f"^{safe_title}$", "$options": "i"}},
                {"_id": 0, "slug": 1, "title": 1},
            ).to_list(3)
            if len(matches) == 1:
                page = matches[0]
            elif len(matches) > 1:
                return await message.reply(
                    "⚠️ More than one page matches that title. Use its exact page URL or slug instead."
                )

        if not page:
            return await message.reply(
                "❌ Page not found. Nothing was deleted. Use the exact page title, slug, or `/title/` URL."
            )

        page_slug = page.get("slug")
        page_title = page.get("title") or page_slug or "Untitled"
        if not page_slug:
            return await message.reply("❌ This page record has no slug. Nothing was deleted.")

        result = await db.catalog_pages.delete_one({"slug": page_slug})
        if not result.deleted_count:
            return await message.reply("❌ Page was not deleted (it may have already been removed).")

        await message.reply(
            "🗑️ **Page deleted successfully**\n\n"
            f"**Title:** {page_title}\n"
            f"**Slug:** `{page_slug}`\n\n"
            "The page is now removed from the catalog database and will no longer appear in public catalog queries."
        )

    @bot.on_message(filters.command("addgroups") & filters.private)
    async def addgroups_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        reply = message.reply_to_message
        source_text = ""
        replied_file_payload: tuple[str, str] | None = None
        if reply:
            source_text = (getattr(reply, "text", None) or getattr(reply, "caption", None) or "")
            if getattr(reply, "document", None) and _is_addgroups_text_document(reply.document):
                try:
                    _ftext = await _extract_text_from_proxy_document(client, reply)
                    if (_ftext or "").strip():
                        replied_file_payload = ((reply.document.file_name or "file.txt"), _ftext)
                except Exception as exc:
                    return await message.reply(f"❌ **Failed to read replied file:** `{html.escape(str(exc))}`")
            for ent in (getattr(reply, "entities", None) or getattr(reply, "caption_entities", None) or []):
                url = getattr(ent, "url", None)
                if url and "/title/" in url:
                    source_text = f"{source_text} {url}"
        parts = (message.text or "").split(maxsplit=1)
        arg_text = parts[1].strip() if len(parts) > 1 else ""
        if arg_text:
            source_text = (source_text + " " + arg_text).strip()

        page_slug = None
        match = re.search(r"/title/([A-Za-z0-9][A-Za-z0-9_-]{0,500})", source_text or "", re.I)
        if match:
            page_slug = match.group(1).lower().rstrip("/")
        elif arg_text:
            url_m = re.search(r"https?://[^\s]+/title/([A-Za-z0-9][A-Za-z0-9_-]{0,500})", arg_text, re.I)
            if url_m:
                page_slug = url_m.group(1).lower().rstrip("/")
            else:
                bare = arg_text.strip("/").split("?")[0].split("#")[0]
                if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,500}", bare):
                    page_slug = bare.lower()

        if not source_text and not arg_text:
            suggestions = await catalog_page_suggestions("", limit=8)
            tip = "\n".join(suggestions) if suggestions else "_No pages in database yet. Create one with /search._"
            return await message.reply(
                "📌 **Usage**\n"
                "• `/addgroups naruto` — search existing website pages by name\n"
                "• Reply to a `/title/...` page link with `/addgroups`\n"
                "• Or: `/addgroups https://yoursite.com/title/slug`\n\n"
                f"**Recent pages:**\n{tip}"
            )

        page = await find_catalog_page(page_slug) if page_slug else None
        if not page:
            q_raw = (arg_text or page_slug or "").strip()
            safe_q = re.escape(q_raw[:80])
            matches = []
            if safe_q:
                matches = await db.catalog_pages.find(
                    {"$or": [
                        {"title": {"$regex": safe_q, "$options": "i"}},
                        {"slug": {"$regex": safe_q, "$options": "i"}},
                    ]},
                    {"_id": 0, "slug": 1, "title": 1, "media_type": 1},
                ).sort([("updated_at", -1), ("created_at", -1)]).to_list(10)

            if not matches:
                return await message.reply(
                    f"❌ Not available on website for <code>{html.escape(q_raw)}</code>.",
                    parse_mode=ParseMode.HTML,
                )

            if len(matches) == 1:
                page = matches[0]
            else:
                pick_rows = []
                for m in matches:
                    mslug = m.get("slug") or ""
                    mtitle = str(m.get("title") or mslug)
                    kind = "TV" if str(m.get("media_type") or "").lower() == "tv" else "Movie"
                    tok = secrets.token_hex(4)
                    _addgroups_slug_tokens[tok] = mslug
                    if replied_file_payload is not None:
                        _addgroups_pending_files[tok] = replied_file_payload
                    pick_rows.append([build_button(f"📁 {mtitle[:38]} · {kind}", callback_data=f"addg:pick:{tok}", style="primary")])
                return await message.reply(
                    f"🔎 <b>Found {len(matches)} pages matching</b> <code>{html.escape(q_raw)}</code>:\nSelect one to add groups:",
                    reply_markup=_kb(pick_rows),
                    parse_mode=ParseMode.HTML,
                )

        page_slug = page.get("slug") or page_slug
        token = secrets.token_hex(4)
        _addgroups_slug_tokens[token] = page_slug
        if replied_file_payload is not None:
            _addgroups_pending_files[token] = replied_file_payload
        if len(_addgroups_slug_tokens) > 500:
            for k in list(_addgroups_slug_tokens.keys())[:200]:
                _addgroups_slug_tokens.pop(k, None)

        kb = _kb([
            [
                build_button("📥 Download", callback_data=f"addg:dl:{token}", style="success"),
                build_button("▶️ Watch", callback_data=f"addg:wt:{token}", style="primary"),
            ]
        ])
        title = page.get("title") or page_slug
        await message.reply(
            f"📁 <b>Add Groups</b> for <b>{html.escape(str(title))}</b>\n"
            f"<code>/title/{html.escape(page_slug)}</code>\n\n"
            f"Choose which section to configure:",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
        )

    @bot.on_callback_query(filters.regex(r"^addg:(dl|wt|pick):"))
    async def addgroups_box_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)

        parts = (callback.data or "").split(":")
        if len(parts) < 3:
            return await callback.answer("Invalid data", show_alert=True)
        if parts[1] == "pick":
            tok = parts[2]
            pslug = _addgroups_slug_tokens.get(tok) or tok
            pg = await find_catalog_page(pslug)
            if not pg:
                return await callback.answer("Page not found in bot DB", show_alert=True)
            pslug = pg.get("slug") or pslug
            ptitle = pg.get("title") or pslug
            kb = _kb([
                [
                    build_button("📥 Download", callback_data=f"addg:dl:{tok}", style="success"),
                    build_button("▶️ Watch", callback_data=f"addg:wt:{tok}", style="primary"),
                ]
            ])
            await callback.message.edit_text(
                f"📁 <b>Add Groups</b> for <b>{html.escape(str(ptitle))}</b>\n"
                f"<code>/title/{html.escape(pslug)}</code>\n\n"
                f"Choose which section to configure:",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
            return await callback.answer()
        box = "download" if parts[1] == "dl" else "watch"
        token_or_slug = parts[2]
        # Resolve short token → full slug (supports unlimited-length slugs)
        page_slug = _addgroups_slug_tokens.get(token_or_slug) or token_or_slug
        page = await find_catalog_page(page_slug)
        if not page:
            return await callback.answer("Page not found in bot DB", show_alert=True)
        page_slug = page.get("slug") or page_slug
        _awaiting_addgroups[user.id] = {"page_slug": page_slug, "box": box, "groups": [], "pending_group": None, "pending_button_name": None}
        pending_file = _addgroups_pending_files.pop(token_or_slug, None)
        # Escape for HTML; long names OK across multiple messages until /done
        safe_slug = html.escape(page_slug)
        try:
            await callback.message.edit_text(
                f"✏️ <b>Configure {box.upper()} groups</b> for <code>{safe_slug}</code>\n\n"
                f"Send groups and buttons in this format (you can send <b>multiple messages</b>):\n\n"
                f"<code>1. Group Name</code>\n"
                f"<code>Button Name: https://example.com/link</code>\n\n"
                f"<code>2. Another Group</code>\n"
                f"<code>Stream: https://...</code>\n"
                f"<code>Mirror: https://...</code>\n\n"
                f"📥 The bot will collect every message or <b>.txt / .json file</b> you send.\n"
                f"✅ When finished, send <b>/done</b> to add all collected groups to the page (or /cancel to abort).",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            await callback.message.reply(
                f"✏️ Send groups/buttons (messages or <b>.txt/.json</b> file) for <b>{box}</b> on <code>{safe_slug}</code>.",
                parse_mode=ParseMode.HTML,
            )
        if pending_file is not None:
            _fname, _ftext = pending_file
            await _ingest_addgroups_text(callback.message, user.id, _ftext, source_label=_fname)
        await callback.answer()

    @bot.on_message(filters.command("done") & filters.private)
    async def addgroups_done_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        if user.id in _awaiting_mixbatch:
            mst = _awaiting_mixbatch.pop(user.id)
            return await _finalize_mixbatch(
                client,
                message,
                user.id,
                mst["prepared"],
                mst.get("names") or [],
                mst["title_label"],
                mst["base_url"],
                mst.get("fs_username") or "",
                mst.get("cache_summary") or "",
            )
        state = _awaiting_addgroups.get(user.id)
        if not state:
            return await message.reply("ℹ️ No active `/addgroups` or `/mixbatch` session.")
        page_slug = state.get("page_slug")
        box = state.get("box") or "watch"
        new_groups = list(state.get("groups") or [])
        if not page_slug:
            _awaiting_addgroups.pop(user.id, None)
            return await message.reply("Session expired. Start `/addgroups` again.")
        if not new_groups:
            return await message.reply("⚠️ No groups collected yet. Send at least one group message first, or `/cancel` to exit.")
        page = await find_catalog_page(page_slug)
        if not page:
            _awaiting_addgroups.pop(user.id, None)
            return await message.reply(
                f"Catalog page `{page_slug}` not found in bot DB.\n"
                "Confirm `DATABASE_NAME` matches the database used by the Vercel website."
            )
        page_slug = page.get("slug") or page_slug
        target_db_name = page.get("_db_name") or getattr(settings, "DATABASE_NAME", None) or "tg_media_bot"
        existing = list(page.get("groups") or [])
        merged = list(existing)

        def _group_signature(group):
            group_box = (group.get("box") or "watch").strip().lower()
            group_name = (group.get("name") or "").strip().casefold()
            buttons = tuple(
                ((button.get("name") or button.get("text") or "").strip().casefold(),
                 (button.get("url") or button.get("link") or "").strip())
                for button in (group.get("buttons") or [])
            )
            return group_box, group_name, buttons

        existing_signatures = {_group_signature(group) for group in existing}
        added_groups = []
        for group in new_groups:
            signature = _group_signature(group)
            if signature in existing_signatures:
                continue
            merged.append(group)
            existing_signatures.add(signature)
            added_groups.append(group)

        cf = await get_active_cloudflare_url()
        if cf:
            from app.utils.helpers import rewrite_page_groups_to_cloudflare
            merged = rewrite_page_groups_to_cloudflare(merged, cf)
        from app.database.connection import client as mongo_client
        target_coll = mongo_client[target_db_name]["catalog_pages"]
        await target_coll.update_one(
            {"slug": page_slug},
            {"$set": {"groups": merged, "updated_at": datetime.datetime.now(datetime.timezone.utc)}},
        )
        _awaiting_addgroups.pop(user.id, None)
        try:
            updated_doc = await target_coll.find_one({"slug": page_slug}, {"_id": 0})
            if updated_doc:
                from app.utils.autoupdate import broadcast_autoupdate
                await broadcast_autoupdate(updated_doc, client=client, new_groups=added_groups)
        except Exception as _au_err:
            logger.debug("autoupdate on /done failed: %s", _au_err)
        total_btns = sum(len(g.get("buttons") or []) for g in added_groups)
        return await message.reply(
            f"✅ **All collected groups saved** for `/{page_slug}`\n\n"
            f"> Box: **{box.upper()}**\n"
            f"> Groups added: `{len(added_groups)}`\n"
            f"> Existing groups kept: `{len(existing)}`\n"
            f"> Buttons added: `{total_btns}`\n"
            f"> Duplicate groups skipped: `{len(new_groups) - len(added_groups)}`\n"
            f"> DB: `{target_db_name}`\n\n"
            f"They are now live on the page Watch/Download section."
        )

    @bot.on_message(filters.command("skip") & filters.private)
    async def mixbatch_skip_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        if user.id not in _awaiting_mixbatch:
            return await message.reply("ℹ️ No active `/mixbatch` session.")
        mst = _awaiting_mixbatch.pop(user.id)
        return await _finalize_mixbatch(
            client,
            message,
            user.id,
            mst["prepared"],
            mst.get("names") or [],
            mst["title_label"],
            mst["base_url"],
            mst.get("fs_username") or "",
            mst.get("cache_summary") or "",
        )

    @bot.on_message(filters.command("cancel") & filters.private)
    async def cancel_command(client, message: Message):
        user = message.from_user
        if not user:
            return
        cleared = []
        if user.id in _awaiting_mixbatch:
            _awaiting_mixbatch.pop(user.id, None)
            cleared.append("/mixbatch")
        if user.id in _awaiting_addgroups:
            _awaiting_addgroups.pop(user.id, None)
            cleared.append("/addgroups")
        if user.id in _awaiting_shortener:
            _awaiting_shortener.pop(user.id, None)
            cleared.append("/shorteners")
        if user.id in _awaiting_bot_token_admins:
            _awaiting_bot_token_admins.discard(user.id)
            cleared.append("/addbots")
        if user.id in _awaiting_proxy_admins:
            _awaiting_proxy_admins.discard(user.id)
            cleared.append("/addproxies")
        if user.id in _awaiting_link_admins:
            _awaiting_link_admins.discard(user.id)
            cleared.append("/link")
        if user.id in _awaiting_restore:
            _awaiting_restore.discard(user.id)
            cleared.append("/save restore")
        if user.id in _awaiting_fspanel:
            _awaiting_fspanel.pop(user.id, None)
            cleared.append("/fspanel")
        if user.id in _awaiting_autoupdate:
            _awaiting_autoupdate.pop(user.id, None)
            cleared.append("/autoubdate")
        if user.id in _awaiting_button:
            _awaiting_button.pop(user.id, None)
            cleared.append("/button")
        if user.id in _awaiting_languages:
            _awaiting_languages.pop(user.id, None)
            cleared.append("/languages")
        if user.id in _awaiting_miniapp:
            _awaiting_miniapp.pop(user.id, None)
            cleared.append("/miniapp")
        if cleared:
            return await message.reply(f"❌ Cancelled active session: {', '.join(cleared)}")
        return await message.reply("ℹ️ No active session to cancel.")

    @bot.on_message(filters.command("changeposter") & filters.private)
    async def changeposter_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        raw_text = (message.text or message.caption or "").strip()
        args_text = re.sub(r"^\s*/changeposter(?:@\w+)?\s*", "", raw_text, flags=re.I).strip()
        urls = re.findall(r'https?://[^\s<>"]+', args_text)

        image_url = ""
        page_ref = ""
        for u in urls:
            if "/title/" in u:
                page_ref = u
            elif not image_url:
                image_url = u.rstrip(".,;)")

        if not page_ref and message.reply_to_message:
            rep = message.reply_to_message
            rep_text = (getattr(rep, "text", None) or getattr(rep, "caption", None) or "")
            for ent in (getattr(rep, "entities", None) or getattr(rep, "caption_entities", None) or []):
                if getattr(ent, "url", None) and "/title/" in ent.url:
                    page_ref = ent.url
                    break
            if not page_ref and getattr(rep, "reply_markup", None):
                for row in (getattr(rep.reply_markup, "inline_keyboard", None) or []):
                    for btn in row:
                        bu = getattr(btn, "url", None) or ""
                        if "/title/" in bu:
                            page_ref = bu
                            break
                    if page_ref:
                        break
            if not page_ref:
                tm = re.search(r'https?://[^\s<>"]*/title/[^\s<>"]+', rep_text)
                if tm:
                    page_ref = tm.group(0)
                elif rep_text.strip():
                    page_ref = rep_text.strip().splitlines()[0].strip()

        if not page_ref:
            # Check remaining non-URL token as slug
            leftover = re.sub(r'https?://[^\s<>"]+', "", args_text).strip()
            if leftover:
                page_ref = leftover.split()[0]

        if not image_url or not page_ref:
            return await message.reply(
                "🖼️ <b>Change Poster / Backdrop</b>\n\n"
                "Reply to a <code>/title/...</code> page link with:\n"
                "<code>/changeposter https://example.com/image.jpg</code>\n\n"
                "Or pass both in one message:\n"
                "<code>/changeposter https://example.com/image.jpg https://yoursite/title/slug</code>",
                parse_mode=ParseMode.HTML,
            )

        slug_m = re.search(r"/title/([^/?#\s]+)", page_ref)
        page_slug = slug_m.group(1) if slug_m else page_ref.strip().strip("/")
        import urllib.parse as _up
        page_slug = _up.unquote(page_slug)

        page = await find_catalog_page(page_slug)
        if not page:
            return await message.reply(f"❌ Catalog page `{page_slug}` not found in DB.")
        page_slug = page.get("slug") or page_slug
        target_db_name = page.get("_db_name") or getattr(settings, "DATABASE_NAME", None) or "tg_media_bot"

        token = secrets.token_urlsafe(6)
        _pending_changeposter[token] = {
            "user_id": user.id,
            "page_slug": page_slug,
            "db_name": target_db_name,
            "image_url": image_url,
            "home": False,
            "page": False,
        }
        if len(_pending_changeposter) > 300:
            for k in list(_pending_changeposter.keys())[:100]:
                _pending_changeposter.pop(k, None)

        def _cp_kb(st: dict, tok: str):
            h = "✅" if st["home"] else "⬜"
            p = "✅" if st["page"] else "⬜"
            return _kb([
                [
                    build_button(f"{h} Home Grid Image", callback_data=f"cp:th:{tok}"),
                    build_button(f"{p} Page Image", callback_data=f"cp:tp:{tok}"),
                ],
                [
                    build_button("✨ Select Both", callback_data=f"cp:both:{tok}"),
                    build_button("💾 Done", callback_data=f"cp:done:{tok}"),
                ],
            ])

        await message.reply(
            f"🖼️ <b>Change Image for</b> <code>/{html.escape(page_slug)}</code>\n"
            f"🔗 <code>{html.escape(image_url)}</code>\n\n"
            f"Select where to replace (you can select one or both), then click <b>Done</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=_cp_kb(_pending_changeposter[token], token),
            disable_web_page_preview=True,
        )

    @bot.on_callback_query(filters.regex(r"^cp:(th|tp|both|done):"))
    async def changeposter_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)
        parts = (callback.data or "").split(":", 2)
        if len(parts) < 3:
            return await callback.answer("Invalid data", show_alert=True)
        action, token = parts[1], parts[2]
        st = _pending_changeposter.get(token)
        if not st:
            return await callback.answer("Session expired. Run /changeposter again.", show_alert=True)
        if st.get("user_id") != user.id:
            return await callback.answer("This menu belongs to another admin.", show_alert=True)

        if action == "th":
            st["home"] = not st["home"]
        elif action == "tp":
            st["page"] = not st["page"]
        elif action == "both":
            st["home"] = True
            st["page"] = True
        elif action == "done":
            if not st["home"] and not st["page"]:
                return await callback.answer("Select Home Grid Image, Page Image, or Both first!", show_alert=True)
            patch = {"backdrop_lang_en": True, "backdrop_lang_en_v2": True, "updated_at": datetime.datetime.now(datetime.timezone.utc)}
            updated_targets = []
            if st["home"]:
                patch["backdrop_path"] = st["image_url"]
                updated_targets.append("Home Grid Image")
            if st["page"]:
                patch["poster_path"] = st["image_url"]
                updated_targets.append("Page Image")
            from app.database.connection import client as mongo_client
            target_coll = mongo_client[st["db_name"]]["catalog_pages"]
            await target_coll.update_one({"slug": st["page_slug"]}, {"$set": patch})
            _pending_changeposter.pop(token, None)
            await callback.message.edit_text(
                f"✅ <b>Image updated</b> for <code>/{html.escape(st['page_slug'])}</code>\n\n"
                f"• Replaced: <b>{', '.join(updated_targets)}</b>\n"
                f"• URL: <code>{html.escape(st['image_url'])}</code>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return await callback.answer("Updated!")

        h = "✅" if st["home"] else "⬜"
        p = "✅" if st["page"] else "⬜"
        kb = _kb([
            [
                build_button(f"{h} Home Grid Image", callback_data=f"cp:th:{token}"),
                build_button(f"{p} Page Image", callback_data=f"cp:tp:{token}"),
            ],
            [
                build_button("✨ Select Both", callback_data=f"cp:both:{token}"),
                build_button("💾 Done", callback_data=f"cp:done:{token}"),
            ],
        ])
        try:
            await callback.message.edit_reply_markup(reply_markup=kb)
        except Exception:
            pass
        await callback.answer()

    @bot.on_message(filters.command("save") & filters.private)
    async def save_command(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")
        kb = _kb([
            [
                build_button("📦 Backup", callback_data="save:backup"),
                build_button("♻️ Restore", callback_data="save:restore"),
            ]
        ])
        await message.reply(
            "💾 **Project Backup / Restore**\n\n"
            "• **Backup** — export databases, settings, catalog, files, groups & configs to `data.zip`\n"
            "• **Restore** — upload a previous `data.zip` to restore supported data\n\n"
            "Choose an action:",
            reply_markup=kb,
        )

    @bot.on_callback_query(filters.regex(r"^save:(backup|restore)$"))
    async def save_action_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or not _is_admin_user(user.id):
            return await callback.answer("Admins only", show_alert=True)
        action = (callback.data or "").split(":")[-1]
        if action == "restore":
            _awaiting_restore.add(user.id)
            try:
                await callback.message.edit_text(
                    "♻️ **Restore mode**\n\n"
                    "Upload the `data.zip` backup file now.\n"
                    "Supported: MongoDB collections export (files, users, catalog_pages, site_settings, access_keys, etc.)."
                )
            except Exception:
                await callback.message.reply("♻️ Upload the `data.zip` backup file now.")
            return await callback.answer()

        # Backup
        await callback.answer("Building backup…")
        status = None
        try:
            status = await callback.message.reply("📦 Collecting project data…")
            work = tempfile.mkdtemp(prefix="hyt_backup_")
            export_dir = os.path.join(work, "data")
            os.makedirs(export_dir, exist_ok=True)

            collections = [
                "files", "users", "catalog_pages", "catalog_categories",
                "site_settings", "access_keys", "cms_pending", "settings",
            ]
            meta = {"version": 1, "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "collections": []}
            for coll_name in collections:
                try:
                    coll = db[coll_name]
                    docs = []
                    async for doc in coll.find({}):
                        # Make JSON-serializable
                        d = {}
                        for k, v in doc.items():
                            if k == "_id":
                                d["_id"] = str(v)
                            elif isinstance(v, datetime.datetime):
                                d[k] = v.isoformat()
                            else:
                                try:
                                    json.dumps(v)
                                    d[k] = v
                                except (TypeError, ValueError):
                                    d[k] = str(v)
                        docs.append(d)
                    out_path = os.path.join(export_dir, f"{coll_name}.json")
                    with open(out_path, "w", encoding="utf-8") as f:
                        json.dump(docs, f, ensure_ascii=False, indent=2)
                    meta["collections"].append({"name": coll_name, "count": len(docs)})
                except Exception as e:
                    logger.warning("Backup collection %s failed: %s", coll_name, e)
                    meta["collections"].append({"name": coll_name, "error": str(e)})

            with open(os.path.join(export_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)

            zip_path = os.path.join(work, "data.zip")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for root, _, files in os.walk(export_dir):
                    for name in files:
                        full = os.path.join(root, name)
                        arc = os.path.relpath(full, work)
                        zf.write(full, arcname=arc)

            await status.edit_text("📤 Uploading backup…")
            await client.send_document(
                chat_id=callback.message.chat.id,
                document=zip_path,
                caption=(
                    "📦 **Project Backup (`data.zip`)**\n\n"
                    f"Collections: {', '.join(c['name'] for c in meta['collections'] if 'count' in c)}\n"
                    f"Exported: `{meta['exported_at']}`\n\n"
                    "Keep this file safe. Use /save → Restore to import it later."
                ),
            )
            try:
                await status.delete()
            except Exception:
                pass
        except Exception as e:
            logger.exception("Backup failed")
            try:
                if status:
                    await status.edit_text(f"❌ Backup failed: `{e}`")
                else:
                    await callback.message.reply(f"❌ Backup failed: `{e}`")
            except Exception:
                pass
        finally:
            try:
                shutil.rmtree(work, ignore_errors=True)
            except Exception:
                pass


    async def _handle_restore_zip(client, message: Message):
        """Restore MongoDB collections from an uploaded data.zip backup."""
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return
        doc = message.document
        if not doc:
            return await message.reply("❌ No document attached.")

        fname = (doc.file_name or "").lower()
        mime = (doc.mime_type or "").lower()
        if not (fname.endswith(".zip") or "zip" in mime):
            return await message.reply("Please upload a `.zip` backup file (`data.zip`).")

        _awaiting_restore.discard(user.id)
        status = await message.reply("♻️ Downloading backup…")
        work = None
        try:
            work = tempfile.mkdtemp(prefix="hyt_restore_")
            zip_path = os.path.join(work, "upload.zip")

            # cbgram: download to an explicit path
            downloaded = await client.download_media(message, file_name=zip_path)
            if not downloaded:
                # Fallback: download into work dir
                downloaded = await client.download_media(message, file_name=work)
            if isinstance(downloaded, str) and downloaded and os.path.isfile(downloaded):
                zip_path = downloaded
            elif not os.path.isfile(zip_path):
                # Search for any downloaded zip in work
                found = None
                for root, _, files in os.walk(work):
                    for n in files:
                        if n.lower().endswith(".zip"):
                            found = os.path.join(root, n)
                            break
                    if found:
                        break
                if not found:
                    return await status.edit_text("❌ Failed to download the ZIP file. Try sending it again.")
                zip_path = found

            await status.edit_text("♻️ Extracting and validating backup…")
            extract_dir = os.path.join(work, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            try:
                with zipfile.ZipFile(zip_path, "r") as zf:
                    # Basic zip-slip protection
                    for info in zf.infolist():
                        dest = os.path.realpath(os.path.join(extract_dir, info.filename))
                        if not dest.startswith(os.path.realpath(extract_dir) + os.sep) and dest != os.path.realpath(extract_dir):
                            raise ValueError(f"Unsafe path in zip: {info.filename}")
                    zf.extractall(extract_dir)
            except zipfile.BadZipFile:
                return await status.edit_text("❌ Invalid ZIP file. Upload a valid `data.zip` backup.")

            # Collect all *.json collection dumps (data/ or nested)
            json_files: list[tuple[str, str]] = []  # (coll_name, path)
            for root, _, files in os.walk(extract_dir):
                for n in files:
                    if not n.endswith(".json") or n == "manifest.json":
                        continue
                    coll_name = n[:-5]
                    # skip junk names
                    if not coll_name or "/" in coll_name or "\\" in coll_name:
                        continue
                    json_files.append((coll_name, os.path.join(root, n)))

            if not json_files:
                return await status.edit_text(
                    "❌ No collection JSON files found in the ZIP.\n"
                    "Expected structure: `data/files.json`, `data/users.json`, …"
                )

            # Optional ObjectId support
            try:
                from bson import ObjectId  # type: ignore
            except Exception:
                ObjectId = None  # type: ignore

            def coerce_id(value):
                if value is None:
                    return None
                if ObjectId is not None and isinstance(value, str) and len(value) == 24:
                    try:
                        return ObjectId(value)
                    except Exception:
                        return value
                return value

            restored: list[str] = []
            total_docs = 0
            for coll_name, fpath in json_files:
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        docs = json.load(f)
                    if not isinstance(docs, list):
                        restored.append(f"{coll_name} (skipped: not a list)")
                        continue
                    coll = db[coll_name]
                    count = 0
                    for d in docs:
                        if not isinstance(d, dict):
                            continue
                        oid = d.get("_id")
                        payload = {k: v for k, v in d.items() if k != "_id"}
                        # Restore ISO datetime strings lightly for known fields
                        for dk, dv in list(payload.items()):
                            if isinstance(dv, str) and len(dv) >= 20 and "T" in dv and dv.endswith(("Z", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9")):
                                try:
                                    payload[dk] = datetime.datetime.fromisoformat(dv.replace("Z", "+00:00"))
                                except Exception:
                                    pass
                        if oid is not None:
                            cid = coerce_id(oid)
                            await coll.update_one({"_id": cid}, {"$set": payload}, upsert=True)
                            # Also try string _id if ObjectId path used
                            if cid is not oid:
                                try:
                                    await coll.update_one({"_id": oid}, {"$set": payload}, upsert=True)
                                except Exception:
                                    pass
                        else:
                            await coll.insert_one(payload)
                        count += 1
                    total_docs += count
                    restored.append(f"`{coll_name}` — {count} docs")
                except Exception as e:
                    logger.warning("Restore %s failed: %s", coll_name, e)
                    restored.append(f"`{coll_name}` — error: {e}")

            body = "✅ **Restore complete**\n\n" + "\n".join(f"• {r}" for r in restored)
            body += f"\n\n📦 Total documents upserted: `{total_docs}`"
            body += "\n\n_Restart the bot if settings (shorteners, URLs) do not apply immediately._"
            await status.edit_text(body)
        except Exception as e:
            logger.exception("Restore failed")
            try:
                await status.edit_text(f"❌ Restore failed: `{e}`")
            except Exception:
                await message.reply(f"❌ Restore failed: `{e}`")
        finally:
            if work:
                shutil.rmtree(work, ignore_errors=True)

    @bot.on_message(filters.document & filters.private)
    async def restore_zip_handler(client, message: Message):
        """Fallback handler if media_handler does not catch the ZIP."""
        user = message.from_user
        if not user or user.id not in _awaiting_restore or not _is_admin_user(user.id):
            return
        await _handle_restore_zip(client, message)

    def _parse_mixbatch_names(raw_lines_text: str) -> list[str]:
        """Parse custom part names from lines (unlimited), stripping optional numbering like '1. '."""
        out: list[str] = []
        for ln in (raw_lines_text or "").splitlines():
            s = ln.strip()
            if not s:
                continue
            cleaned = re.sub(r"^\s*\d+\s*[.):\-]\s*", "", s).strip()
            out.append(cleaned or s)
        return out

    async def _finalize_mixbatch(
        client,
        message: Message,
        user_id: int,
        prepared: list[dict],
        names: list[str],
        title_label: str,
        base_url: str,
        fs_username: str,
        cache_summary: str,
    ):
        tok = generate_short_code(10)
        mix_code = f"mix_{tok}"
        items: list[dict] = []
        bundle_groups: list[dict] = []
        codes: list[str] = []
        for i, item in enumerate(prepared, start=1):
            custom_name = (names[i - 1].strip() if i - 1 < len(names) and names[i - 1].strip() else f"Part {i}")
            sc = item["short_code"]
            items.append({
                "index": i,
                "name": custom_name,
                "short_code": sc,
                "filename": item["filename"],
                "file_size": item["file_size"],
            })
            codes.append(sc)
            bundle_groups.append({
                "name": custom_name,
                "buttons": [{"name": custom_name, "code": sc}],
            })

        now_dt = datetime.datetime.utcnow()
        await db.mixbatches.update_one(
            {"_id": mix_code},
            {"$set": {
                "token": tok,
                "title": title_label,
                "items": items,
                "codes": codes,
                "created_by": user_id,
                "created_at": now_dt,
            }},
            upsert=True,
        )
        await db.filestore_bundles.update_one(
            {"_id": f"grp:{tok}"},
            {"$set": {
                "codes": codes,
                "groups": bundle_groups,
                "slug": "",
                "title": title_label,
                "created_at": now_dt,
            }},
            upsert=True,
        )

        watch_url = f"{base_url}/watch/{mix_code}"
        lines = [
            f"✅ <b>MixBatch Generated</b> (<code>{len(items)}</code> parts · {html.escape(cache_summary)})",
            f"🎬 <b>Title:</b> {html.escape(title_label)}",
            f"▶️ <b>Watch / Stream (All Parts):</b> <code>{html.escape(watch_url)}</code>",
        ]
        if fs_username:
            fs_url = f"https://t.me/{fs_username}?start=grp_{tok}"
            lines.append(f"📥 <b>Get All Files in Bot:</b> <code>{html.escape(fs_url)}</code>")
        lines.append("")
        preview_limit = 25
        for it in items[:preview_limit]:
            lines.append(f"{it['index']}. <b>{html.escape(it['name'])}</b>")
        if len(items) > preview_limit:
            lines.append(f"<i>…and {len(items) - preview_limit} more part(s)</i>")

        text_out = "\n".join(lines)
        if len(text_out) > 3800:
            import io as _io
            txt_body = (
                f"MixBatch Generated ({len(items)} parts | {cache_summary})\n"
                f"Title: {title_label}\n"
                f"Watch URL: {watch_url}\n"
                + (f"Bot URL: https://t.me/{fs_username}?start=grp_{tok}\n" if fs_username else "")
                + "=" * 48 + "\n\n"
                + "\n".join(f"{it['index']}. {it['name']} -> {base_url}/watch/{it['short_code']}" for it in items)
            )
            buf = _io.BytesIO(txt_body.encode("utf-8"))
            buf.name = f"mixbatch_{tok}.txt"
            return await message.reply_document(
                document=buf,
                caption=f"✅ <b>MixBatch Generated ({len(items)} parts)</b>\n▶️ <code>{html.escape(watch_url)}</code>",
                parse_mode=ParseMode.HTML,
            )
        return await message.reply(text_out, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

    async def _scan_batch_range(client, status: Message, header_text: str, user_id: int, cmd_name: str = "batch"):
        """Shared range parser + persistent cache + auto-rescan if unavailable."""
        global _batch_cache_index_ready
        force_new = bool(re.search(r"(?:^|\s)-new(?=\s|$)", header_text, re.I))
        text = re.sub(r"(?:^|\s)-new(?=\s|$)", " ", header_text, flags=re.I).strip()

        link_re = re.compile(
            r"https?://(?:t|telegram)\.(?:me|dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]+)/(?:\d+/)?(\d+))(?:\?[^\s]*)?",
            re.I,
        )
        range_re = re.compile(
            r"https?://(?:t|telegram)\.(?:me|dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]+)/(?:\d+/)?(\d+))(?:\?[^\s\-]*)?"
            r"\s*[-–]\s*"
            r"(?:https?://(?:t|telegram)\.(?:me|dog)/(?:c/(\d+)/(?:\d+/)?(\d+)|([A-Za-z0-9_]+)/(?:\d+/)?(\d+))(?:\?[^\s]*)?|(\d+))",
            re.I,
        )

        chat_ref = None
        start_id = end_id = None
        matched_span: tuple[int, int] | None = None

        range_m = range_re.search(text)
        if range_m:
            matched_span = range_m.span()
            if range_m.group(1):
                chat_ref = int("-100" + range_m.group(1))
                start_id = int(range_m.group(2))
            else:
                chat_ref = "@" + range_m.group(3)
                start_id = int(range_m.group(4))
            if range_m.group(5):
                end_chat = int("-100" + range_m.group(5))
                end_id = int(range_m.group(6))
                if end_chat != chat_ref:
                    await status.edit_text("❌ Start and end must be in the same channel.")
                    return None
            elif range_m.group(7):
                end_chat_name = range_m.group(7)
                end_id = int(range_m.group(8))
                if ("@" + end_chat_name).lower() != str(chat_ref).lower():
                    await status.edit_text("❌ Start and end must be in the same channel.")
                    return None
            else:
                end_id = int(range_m.group(9))
        else:
            matches = list(link_re.finditer(text))
            if len(matches) >= 2:
                def _parse_link(m):
                    if m.group(1):
                        return int("-100" + m.group(1)), int(m.group(2))
                    return "@" + m.group(3), int(m.group(4))

                chat1, id1 = _parse_link(matches[0])
                chat2, id2 = _parse_link(matches[-1])
                if str(chat1).lower() != str(chat2).lower():
                    await status.edit_text("❌ Start and end must be in the same channel.")
                    return None
                chat_ref, start_id, end_id = chat1, id1, id2
                matched_span = (matches[0].start(), matches[-1].end())
            elif len(matches) == 1:
                m = matches[0]
                if m.group(1):
                    chat_ref = int("-100" + m.group(1))
                    start_id = int(m.group(2))
                else:
                    chat_ref = "@" + m.group(3)
                    start_id = int(m.group(4))
                bare = re.search(r"(\d+)\s*[-–]\s*(\d+)", text)
                if bare:
                    a, b = int(bare.group(1)), int(bare.group(2))
                    start_id, end_id = min(a, b), max(a, b)
                    matched_span = (min(m.start(), bare.start()), max(m.end(), bare.end()))

        if chat_ref is None or start_id is None or end_id is None:
            usage_example = (
                "<code>/mixbatch https://t.me/c/1234567890/2081-2083 -new {Title}</code>\n"
                "<code>1. Part 1</code>\n<code>2. Part 2</code>\n<code>3. Part 3</code>"
                if cmd_name == "mixbatch"
                else "<code>/batch -new https://t.me/c/1234567890/2081-2083 The Ramparts of Ice</code>"
            )
            await status.edit_text(
                f"📌 <b>Usage (/{cmd_name})</b>\n\n"
                f"{usage_example}\n\n"
                "• <b>Persistent Cache:</b> Reuses previously scanned message IDs automatically (auto-rescans if unavailable)\n"
                "• <b><code>-new</code> flag:</b> Bypasses cache and forces a fresh scan\n"
                "• <b>Filter:</b> Optional filename/caption filter (with or without <code>{...}</code>)",
                parse_mode=ParseMode.HTML,
            )
            return None

        if end_id < start_id:
            start_id, end_id = end_id, start_id

        try:
            chat_obj = await _warm_chat_peer(client, chat_ref)
            resolved_chat_id = chat_obj.id
            chat_title = getattr(chat_obj, "title", None) or getattr(chat_obj, "username", None) or str(resolved_chat_id)
        except Exception as e:
            await status.edit_text(
                f"❌ Cannot access chat <code>{html.escape(str(chat_ref))}</code>\n\n"
                f"<code>{html.escape(type(e).__name__)}: {html.escape(str(e)[:200])}</code>\n\n"
                "Add the bot as a member (or admin) of that channel/group and try again.",
                parse_mode=ParseMode.HTML,
            )
            return None

        # Extract filter safely without corrupting numbers inside the filter itself
        if matched_span is not None:
            filter_src = text[:matched_span[0]] + " " + text[matched_span[1]:]
        else:
            filter_src = text
        filter_src = re.sub(rf"^\s*/{cmd_name}(?:@\w+)?\b", "", filter_src, flags=re.I)
        filter_src = re.sub(r"https?://(?:t|telegram)\.(?:me|dog)/(?:c/\d+|[A-Za-z0-9_]+)/(?:\d+/)?\d+(?:\?[^\s]*)?", " ", filter_src, flags=re.I)
        filter_text = re.sub(r"\s+", " ", filter_src).strip(" \t\r\n-–|:")
        if len(filter_text) >= 2 and filter_text.startswith("{") and filter_text.endswith("}"):
            filter_text = filter_text[1:-1].strip()
        filter_key = filter_text.casefold()

        base_url = (
            (await _resolve_preferred_base_url())
            or (await get_watch_page_base_url())
            or (await get_active_cloudflare_url())
            or (await get_active_website_url())
            or settings.BASE_URL
            or settings.WEBSITE_URL
        )
        base_url = str(base_url or "").rstrip("/")
        if not base_url:
            await status.edit_text("❌ No public website URL configured. Set /baseurl and try again.")
            return None

        runtime_cfg = await db.site_settings.find_one({"_id": "runtime"}) or {}
        downloads_enabled = runtime_cfg.get("downloads_enabled", True)
        streaming_enabled = runtime_cfg.get("streaming_enabled", True)
        fs_username = (runtime_cfg.get("filestore_bot_username") or "").strip().lstrip("@")

        if not _batch_cache_index_ready:
            try:
                await db.batch_msg_cache.create_index([("chat_id", 1), ("msg_id", 1)], unique=True)
            except Exception:
                pass
            _batch_cache_index_ready = True

        total = end_id - start_id + 1
        cached_map: dict[int, dict] = {}
        if not force_new:
            async for cdoc in db.batch_msg_cache.find(
                {"chat_id": resolved_chat_id, "msg_id": {"$gte": start_id, "$lte": end_id}},
                {"_id": 0},
            ):
                mid_val = cdoc.get("msg_id")
                if mid_val is not None:
                    # Treat corrupt cache entries (has_media=True without file_id) as missing
                    if cdoc.get("has_media") and not cdoc.get("file_id"):
                        continue
                    cached_map[int(mid_val)] = cdoc

        missing_ids = [mid for mid in range(start_id, end_id + 1) if mid not in cached_map]
        cache_hits = len(cached_map)

        if force_new:
            scan_note = f"🔄 <b>Fresh scan (<code>-new</code>)</b>: scanning all <code>{total}</code> messages (cache bypassed)…"
        elif cache_hits > 0 and missing_ids:
            scan_note = (
                f"⚡ <b>Using cached data</b> for <code>{cache_hits}/{total}</code> messages — "
                f"scanning <code>{len(missing_ids)}</code> missing message IDs…"
            )
        elif cache_hits > 0 and not missing_ids:
            scan_note = f"⚡ <b>100% Cache Hit</b> (<code>{cache_hits}/{total}</code> messages) — checking links…"
        else:
            scan_note = f"⚡ Scanning <code>{total}</code> messages at max speed…"

        await status.edit_text(
            f"🔄 Processing <b>{html.escape(str(chat_title))}</b>\n"
            f"Range: <code>{start_id}</code>–<code>{end_id}</code>\n"
            + (f"Filter: <b>{html.escape(filter_text)}</b>\n" if filter_text else "")
            + scan_note,
            parse_mode=ParseMode.HTML,
        )

        import time as _time
        errors: list[str] = []
        newly_scanned: dict[int, dict] = {}

        def _extract_cache_entry(mid: int, source_msg) -> dict:
            if not source_msg or getattr(source_msg, "empty", False) or not _is_media_message(source_msg):
                return {"chat_id": resolved_chat_id, "msg_id": mid, "has_media": False}
            media = (
                source_msg.document or source_msg.video or source_msg.audio
                or source_msg.animation or source_msg.photo or source_msg.voice
                or source_msg.video_note
            )
            if source_msg.document:
                file_name = media.file_name or "file"
                mime_type = media.mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream"
                file_size = getattr(media, "file_size", None) or 0
            elif source_msg.video:
                file_name = getattr(media, "file_name", None) or f"video_{media.file_unique_id}.mp4"
                mime_type = media.mime_type or "video/mp4"
                file_size = getattr(media, "file_size", None) or 0
            elif source_msg.audio:
                file_name = media.file_name or f"audio_{media.file_unique_id}.mp3"
                mime_type = media.mime_type or "audio/mpeg"
                file_size = getattr(media, "file_size", None) or 0
            elif source_msg.animation:
                file_name = getattr(media, "file_name", None) or f"animation_{media.file_unique_id}.mp4"
                mime_type = media.mime_type or "video/mp4"
                file_size = getattr(media, "file_size", None) or 0
            elif source_msg.photo:
                media = source_msg.photo[-1] if isinstance(source_msg.photo, (list, tuple)) else source_msg.photo
                file_name, mime_type = f"photo_{media.file_unique_id}.jpg", "image/jpeg"
                file_size = getattr(media, "file_size", None) or 0
            elif source_msg.voice:
                file_name, mime_type = f"voice_{media.file_unique_id}.ogg", media.mime_type or "audio/ogg"
                file_size = getattr(media, "file_size", None) or 0
            else:
                file_name, mime_type = f"video_note_{media.file_unique_id}.mp4", "video/mp4"
                file_size = getattr(media, "file_size", None) or 0

            caption = getattr(source_msg, "caption", None) or getattr(source_msg, "text", None) or ""
            file_name = extract_filename_from_caption(caption, file_name)
            file_id = getattr(media, "file_id", None)
            if not file_id:
                return {"chat_id": resolved_chat_id, "msg_id": mid, "has_media": False}
            src_chat_id = source_msg.chat.id if source_msg.chat else resolved_chat_id
            return {
                "chat_id": resolved_chat_id,
                "src_chat_id": src_chat_id,
                "msg_id": mid,
                "has_media": True,
                "file_id": file_id,
                "file_unique_id": str(getattr(media, "file_unique_id", mid)),
                "filename": file_name,
                "mime_type": mime_type,
                "file_size": int(file_size or 0),
                "caption": caption[:1000],
            }

        async def _scan_ids(target_ids: list[int], label: str) -> dict[int, dict]:
            scanned_out: dict[int, dict] = {}
            failed_ids: set[int] = set()
            if not target_ids:
                return scanned_out
            chunks_to_fetch = [target_ids[i : i + 200] for i in range(0, len(target_ids), 200)]
            done_cnt = 0
            total_cnt = len(target_ids)
            last_ui_at = _time.monotonic()
            fetch_sem = asyncio.Semaphore(8)

            async def _push_scan_progress(force_ui: bool = False):
                nonlocal last_ui_at
                now_ts = _time.monotonic()
                if not force_ui and (now_ts - last_ui_at) < 1.2:
                    return
                last_ui_at = now_ts
                pct = min(100, int((done_cnt / max(1, total_cnt)) * 100))
                filled = int(round((pct / 100) * 16))
                bar = "█" * filled + "░" * (16 - filled)
                try:
                    await status.edit_text(
                        f"{label}\n<code>[{bar}]</code> <b>{pct}%</b> ({done_cnt}/{total_cnt})",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

            async def _fetch_chunk(chunk_ids: list[int]):
                nonlocal done_cnt
                async with fetch_sem:
                    by_id = {}
                    for attempt in range(2):
                        try:
                            fetched = await client.get_messages(resolved_chat_id, chunk_ids)
                            if not isinstance(fetched, list):
                                fetched = [fetched]
                            by_id = {getattr(item, "id", None): item for item in fetched if item is not None}
                            break
                        except Exception as batch_error:
                            wait_sec = getattr(batch_error, "value", None)
                            if wait_sec and attempt == 0:
                                await asyncio.sleep(min(int(wait_sec) + 1, 30))
                                continue
                            logger.warning("batch chunk %s-%s fallback: %s", chunk_ids[0], chunk_ids[-1], batch_error)
                            for mid in chunk_ids:
                                try:
                                    item = await client.get_messages(resolved_chat_id, mid)
                                    if isinstance(item, list):
                                        item = item[0] if item else None
                                    if item is not None:
                                        by_id[mid] = item
                                except Exception as item_err:
                                    failed_ids.add(mid)
                                    if len(errors) < 6:
                                        errors.append(f"• msg {mid}: {html.escape(str(item_err)[:120])}")
                            break
                    for mid in chunk_ids:
                        if mid in failed_ids:
                            continue
                        scanned_out[mid] = _extract_cache_entry(mid, by_id.get(mid))
                    done_cnt += len(chunk_ids)
                    await _push_scan_progress()

            await asyncio.gather(*(_fetch_chunk(ch) for ch in chunks_to_fetch))
            await _push_scan_progress(force_ui=True)

            if scanned_out:
                try:
                    from pymongo import UpdateOne
                    now_dt = datetime.datetime.utcnow()
                    ops = [
                        UpdateOne(
                            {"chat_id": resolved_chat_id, "msg_id": mid},
                            {"$set": {**entry, "updated_at": now_dt}},
                            upsert=True,
                        )
                        for mid, entry in scanned_out.items()
                    ]
                    for i in range(0, len(ops), 500):
                        await db.batch_msg_cache.bulk_write(ops[i : i + 500], ordered=False)
                except Exception as cache_err:
                    logger.warning("batch_msg_cache write failed: %s", cache_err)
            return scanned_out

        if missing_ids:
            newly_scanned = await _scan_ids(missing_ids, scan_note)

        def _build_prepared(use_fresh_only: bool = False) -> list[dict]:
            out: list[dict] = []
            for mid in range(start_id, end_id + 1):
                entry = newly_scanned.get(mid) if use_fresh_only else (newly_scanned.get(mid) or cached_map.get(mid))
                if not entry or not entry.get("has_media") or not entry.get("file_id"):
                    continue
                file_name = entry.get("filename") or "file"
                mime_type = (entry.get("mime_type") or "").lower().strip()
                if file_name.lower().strip().endswith(".txt") or mime_type == "text/plain":
                    continue
                caption = entry.get("caption") or ""
                if filter_key and cmd_name != "mixbatch" and filter_key not in f"{file_name}\n{caption}".casefold():
                    continue
                out.append({
                    "msg_id": mid,
                    "chat_id": entry.get("src_chat_id") or resolved_chat_id,
                    "file_id": entry.get("file_id") or "",
                    "file_unique_id": str(entry.get("file_unique_id") or mid),
                    "filename": file_name,
                    "mime_type": entry.get("mime_type") or "application/octet-stream",
                    "file_size": int(entry.get("file_size") or 0),
                })
            return out

        prepared = _build_prepared(use_fresh_only=force_new)

        # Auto-rescan if cached entries yielded no available media
        rescanned = False
        if not prepared and not force_new and cache_hits > 0:
            rescan_ids = [mid for mid in range(start_id, end_id + 1) if mid in cached_map]
            if rescan_ids:
                rescanned = True
                rescan_note = f"🔄 <b>Unavailable in cache</b> — rescanning <code>{len(rescan_ids)}</code> messages…"
                extra_scanned = await _scan_ids(rescan_ids, rescan_note)
                newly_scanned.update(extra_scanned)
                prepared = _build_prepared(use_fresh_only=True)

        if not prepared:
            err_block = ("\n\n" + "\n".join(errors)) if errors else ""
            await status.edit_text(
                f"❌ No matching media found in messages <code>{start_id}</code>–<code>{end_id}</code> "
                f"of <b>{html.escape(str(chat_title))}</b>."
                + (f"\nFilename filter: <b>{html.escape(filter_text)}</b>" if filter_text else "")
                + f"{err_block}\n\n"
                "Checklist:\n"
                "• Bot is a member/admin of the channel\n"
                "• Message IDs are correct and contain media\n"
                "• Filename filter matches the file caption/name",
                parse_mode=ParseMode.HTML,
            )
            return None

        by_chat: dict[int, list[int]] = {}
        for item in prepared:
            by_chat.setdefault(item["chat_id"], []).append(item["msg_id"])
        existing_map: dict[tuple[int, int], dict] = {}
        for cid, mids in by_chat.items():
            async for doc in files_col.find(
                {"chat_id": cid, "message_id": {"$in": mids}},
                {"chat_id": 1, "message_id": 1, "short_code": 1, "filename": 1},
            ):
                if doc.get("short_code"):
                    existing_map[(doc["chat_id"], doc["message_id"])] = doc

        new_docs = []
        for item in prepared:
            key = (item["chat_id"], item["msg_id"])
            ex = existing_map.get(key)
            if ex:
                item["short_code"] = ex["short_code"]
                if ex.get("filename") != item["filename"]:
                    await files_col.update_one({"_id": ex["_id"]}, {"$set": {"filename": item["filename"]}})
            else:
                sc = generate_short_code()
                item["short_code"] = sc
                _fm = FileMetadata(
                    file_id=item["file_id"],
                    file_unique_id=item["file_unique_id"],
                    filename=item["filename"],
                    mime_type=item["mime_type"],
                    file_size=item["file_size"],
                    uploader_id=user_id,
                    short_code=sc,
                    chat_id=item["chat_id"],
                    message_id=item["msg_id"],
                    expiry_time=None,
                )
                new_docs.append(_fm.model_dump() if hasattr(_fm, "model_dump") else _fm.dict())
        if new_docs:
            try:
                await files_col.insert_many(new_docs, ordered=False)
            except Exception as ins_err:
                logger.warning("files_col insert_many partial error: %s", ins_err)

        if force_new:
            cache_summary = f"Fresh scan (-new): {total}"
        elif rescanned:
            cache_summary = f"Auto-rescanned: {total}"
        else:
            cache_summary = f"Cached: {cache_hits} · Scanned: {len(missing_ids)}"

        return {
            "prepared": prepared,
            "chat_title": chat_title,
            "start_id": start_id,
            "end_id": end_id,
            "filter_text": filter_text,
            "base_url": base_url,
            "downloads_enabled": downloads_enabled,
            "streaming_enabled": streaming_enabled,
            "fs_username": fs_username,
            "cache_summary": cache_summary,
        }

    @bot.on_message(filters.command("batch") & filters.private)
    async def batch_command(client, message: Message):
        """Ultra-fast batch link generator with persistent MongoDB message-ID cache,
        auto-rescan when unavailable, -new flag to force fresh scan, and .txt export.
        """
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")

        status = await message.reply("⏳ Parsing batch range…")
        raw_text = (message.text or message.caption or "").strip()

        try:
            scan = await _scan_batch_range(client, status, raw_text, user.id, cmd_name="batch")
            if not scan:
                return

            prepared = scan["prepared"]
            base_url = scan["base_url"]
            downloads_enabled = scan["downloads_enabled"]
            streaming_enabled = scan["streaming_enabled"]
            fs_username = scan["fs_username"]
            cache_summary = scan["cache_summary"]
            chat_title = scan["chat_title"]
            start_id = scan["start_id"]
            end_id = scan["end_id"]
            filter_text = scan["filter_text"]

            results: list[str] = []
            plain_results: list[str] = []
            idx = 0
            for item in prepared:
                idx += 1
                short_code = item["short_code"]
                file_name = item["filename"]
                file_size = item["file_size"]
                size_str = format_bytes(file_size) if file_size else "—"
                block = (
                    f"{idx}. 📁 File: {html.escape(file_name)}\n\n"
                    f"📦 Size: {size_str}\n\n"
                    f"🔗 Generated Links\n\n"
                )
                pblock = f"{idx}. File: {file_name}\nSize: {size_str}\n"
                if downloads_enabled and base_url:
                    dl = f"{base_url}/dl/{short_code}"
                    block += f"⬇️ Direct Download: <code>{html.escape(dl)}</code>\n\n"
                    pblock += f"Download: {dl}\n"
                elif fs_username:
                    dl = f"https://t.me/{fs_username}?start=file_{short_code}"
                    block += f"📥 Get File in Bot: <code>{html.escape(dl)}</code>\n\n"
                    pblock += f"Get File in Bot: {dl}\n"
                if streaming_enabled and base_url:
                    watch = f"{base_url}/watch/{short_code}"
                    block += f"▶️ Watch / Stream: <code>{html.escape(watch)}</code>\n"
                    pblock += f"Watch: {watch}\n"
                results.append(block)
                plain_results.append(pblock)

            header = f"✅ <b>Batch Generated</b> ({idx} file{'s' if idx != 1 else ''} · {cache_summary})\n\n"
            chunks: list[str] = []
            current = header
            for block in results:
                if len(current) + len(block) + 2 > 3500:
                    chunks.append(current.rstrip())
                    current = header + "<i>(continued)</i>\n\n" + block + "\n"
                else:
                    current += block + "\n"
            if current.strip():
                chunks.append(current.rstrip())

            try:
                await status.delete()
            except Exception:
                pass

            if len(chunks) > 3:
                import io as _io
                txt_body = (
                    f"Batch Generated ({idx} files | {cache_summary})\n"
                    f"Chat: {chat_title} ({start_id}-{end_id})\n"
                    + (f"Filter: {filter_text}\n" if filter_text else "")
                    + "=" * 48
                    + "\n\n"
                    + "\n".join(plain_results)
                )
                buf = _io.BytesIO(txt_body.encode("utf-8"))
                buf.name = f"batch_{start_id}_{end_id}.txt"
                await message.reply_document(
                    document=buf,
                    caption=(
                        f"✅ <b>Batch Generated ({idx} files)</b>\n"
                        f"> {cache_summary}\n"
                        f"> Output exceeded 3 messages, sent as <code>.txt</code>."
                    ),
                    parse_mode=ParseMode.HTML,
                )
            else:
                for chunk in chunks:
                    await message.reply(chunk, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

        except Exception as e:
            import traceback as _tb_mod
            logger.exception("batch_command failed: %s", e)
            try:
                await status.edit_text(f"❌ Batch failed: <code>{html.escape(type(e).__name__)}: {html.escape(str(e)[:200])}</code>", parse_mode=ParseMode.HTML)
            except Exception:
                pass

    @bot.on_message(filters.command("mixbatch") & filters.private)
    async def mixbatch_command(client, message: Message):
        """Combine all files in a Telegram range into ONE watch link with custom part names."""
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")

        _awaiting_mixbatch.pop(user.id, None)
        raw_text = (message.text or message.caption or "").strip()
        lines = raw_text.splitlines()
        header_line = lines[0].strip() if lines else ""
        inline_names = _parse_mixbatch_names("\n".join(lines[1:])) if len(lines) > 1 else []
        if message.reply_to_message:
            rep_txt = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()
            if rep_txt and not re.search(r"https?://(?:t|telegram)\.(?:me|dog)/", header_line, re.I):
                rep_lines = rep_txt.splitlines()
                if re.search(r"https?://(?:t|telegram)\.(?:me|dog)/", rep_lines[0], re.I):
                    header_line = f"{header_line} {rep_lines[0].strip()}".strip()
                    if not inline_names and len(rep_lines) > 1:
                        inline_names = _parse_mixbatch_names("\n".join(rep_lines[1:]))
                elif not inline_names:
                    inline_names = _parse_mixbatch_names(rep_txt)
            elif rep_txt and not inline_names:
                inline_names = _parse_mixbatch_names(rep_txt)

        status = await message.reply("⏳ Parsing MixBatch range…")
        try:
            scan = await _scan_batch_range(client, status, header_line, user.id, cmd_name="mixbatch")
            if not scan:
                return

            prepared = scan["prepared"]
            title_label = scan["filter_text"] or str(scan["chat_title"]) or "MixBatch Playlist"

            if inline_names:
                try:
                    await status.delete()
                except Exception:
                    pass
                return await _finalize_mixbatch(
                    client,
                    message,
                    user.id,
                    prepared,
                    inline_names,
                    title_label,
                    scan["base_url"],
                    scan["fs_username"],
                    scan["cache_summary"],
                )

            _awaiting_mixbatch[user.id] = {
                "prepared": prepared,
                "names": [],
                "title_label": title_label,
                "base_url": scan["base_url"],
                "fs_username": scan["fs_username"],
                "cache_summary": scan["cache_summary"],
            }
            sample_list = "\n".join(
                f"{i}. <code>{html.escape(it['filename'][:48])}</code>"
                for i, it in enumerate(prepared[:8], start=1)
            )
            more_txt = f"\n<i>…and {len(prepared) - 8} more</i>" if len(prepared) > 8 else ""
            await status.edit_text(
                f"✅ Found <b>{len(prepared)}</b> files in range (<i>{html.escape(scan['cache_summary'])}</i>)\n\n"
                f"{sample_list}{more_txt}\n\n"
                "📝 <b>Now send custom names for each file</b> (one per line, unlimited — e.g.):\n"
                "<code>1. Part 1 1080p</code>\n"
                "<code>2. Part 1 1080p Season</code>\n"
                "<code>3. Part 2 1080p</code>\n\n"
                "Send <b>/done</b> when finished, <b>/skip</b> for default names, or <b>/cancel</b> to abort.",
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.exception("mixbatch_command failed: %s", e)
            try:
                await status.edit_text(f"❌ MixBatch failed: <code>{html.escape(type(e).__name__)}: {html.escape(str(e)[:200])}</code>", parse_mode=ParseMode.HTML)
            except Exception:
                pass

    @bot.on_message(filters.command("ss"))
    async def ss_command(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id) and not await is_access_allowed(user.id):
            return await message.reply("🔒 This bot is restricted by the administrator.")
        _fsub_ok, invite_rows, body = await check_fsub_status(client, user.id)
        if not _fsub_ok:
            return await message.reply(
                body,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )
        target = message.reply_to_message
        if not target or not _is_media_message(target):
            return await message.reply(
                "📸 **Screenshots**\n\n"
                "> Reply to a **video / document / animation** with `/ss`,\n"
                "> then pick how many screenshots to generate."
            )
        chat_id = target.chat.id
        msg_id = target.id
        rows = [
            [
                build_button("1", callback_data=f"ss:{chat_id}:{msg_id}:1"),
                build_button("3", callback_data=f"ss:{chat_id}:{msg_id}:3"),
                build_button("5", callback_data=f"ss:{chat_id}:{msg_id}:5"),
            ],
            [
                build_button("10", callback_data=f"ss:{chat_id}:{msg_id}:10"),
                build_button("20", callback_data=f"ss:{chat_id}:{msg_id}:20"),
                build_button("30", callback_data=f"ss:{chat_id}:{msg_id}:30"),
            ],
        ]
        await message.reply(
            "📸 **How many screenshots?**\n\n"
            "> Choose a count. Frames are taken evenly across the media.",
            reply_markup=_kb(rows),
        )

    @bot.on_message(filters.command("sv"))
    async def sv_command(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id) and not await is_access_allowed(user.id):
            return await message.reply("🔒 This bot is restricted by the administrator.")
        _fsub_ok, invite_rows, body = await check_fsub_status(client, user.id)
        if not _fsub_ok:
            return await message.reply(
                body,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )
        target = message.reply_to_message
        if not target or not _is_media_message(target):
            return await message.reply(
                "🎬 **Sample Video**\n\n"
                "> Reply to a **video / document / media** with `/sv`,\n"
                "> then pick the sample length in seconds."
            )
        chat_id = target.chat.id
        msg_id = target.id
        rows = [
            [
                build_button("5s", callback_data=f"sv:{chat_id}:{msg_id}:5"),
                build_button("10s", callback_data=f"sv:{chat_id}:{msg_id}:10"),
                build_button("20s", callback_data=f"sv:{chat_id}:{msg_id}:20"),
            ],
            [
                build_button("30s", callback_data=f"sv:{chat_id}:{msg_id}:30"),
                build_button("60s", callback_data=f"sv:{chat_id}:{msg_id}:60"),
                build_button("120s", callback_data=f"sv:{chat_id}:{msg_id}:120"),
            ],
        ]
        await message.reply(
            "🎬 **Sample length?**\n\n"
            "> Choose how many seconds from the start of the media.",
            reply_markup=_kb(rows),
        )

    @bot.on_callback_query(filters.regex(r"^ss:"))
    async def ss_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or user.is_bot:
            return
        if not await is_access_allowed(user.id):
            return await callback.answer("Restricted by administrator", show_alert=True)
        try:
            _, chat_s, msg_s, count_s = callback.data.split(":", 3)
            chat_id, msg_id, count = int(chat_s), int(msg_s), int(count_s)
        except Exception:
            return await callback.answer("Invalid request", show_alert=True)

        await callback.answer("Generating screenshots…")
        status = await callback.message.reply(f"📸 Generating **{count}** screenshot(s)…")
        work = None
        try:
            src_msg = await client.get_messages(chat_id, msg_id)
            if isinstance(src_msg, list):
                src_msg = src_msg[0] if src_msg else None
            if not src_msg or not _is_media_message(src_msg):
                return await status.edit_text("❌ Media not found or no longer available.")

            source = local_tg_stream_url(chat_id, msg_id)
            work = make_work_dir("ss_")
            await status.edit_text(f"🖼️ Random frames from stream (anywhere)…")
            shots = await generate_screenshots(source, count, os.path.join(work, "out"), region="anywhere")
            if not shots:
                await status.edit_text("⬇️ Stream seek failed — downloading once…")
                media_path = os.path.join(work, "input.bin")
                await download_message_media(client, src_msg, media_path)
                shots = await generate_screenshots(media_path, count, os.path.join(work, "out2"), region="anywhere")
            if not shots:
                return await status.edit_text("❌ Could not extract screenshots from this file.")

            from cbgram.types import InputMediaPhoto
            for i in range(0, len(shots), 10):
                batch = shots[i : i + 10]
                media = []
                for j, p in enumerate(batch):
                    cap = f"Screenshot {i + j + 1}/{len(shots)}" if j == 0 else None
                    media.append(InputMediaPhoto(p, caption=cap))
                await client.send_media_group(callback.message.chat.id, media)

            await status.edit_text(f"✅ Sent **{len(shots)}** screenshot(s).")
        except Exception as e:
            logger.exception("ss_callback failed")
            try:
                await status.edit_text(f"❌ Screenshot failed: `{e}`")
            except Exception:
                pass
        finally:
            cleanup_dir(work)

    @bot.on_callback_query(filters.regex(r"^sv:"))
    async def sv_callback(client, callback: CallbackQuery):
        user = callback.from_user
        if not user or user.is_bot:
            return
        if not await is_access_allowed(user.id):
            return await callback.answer("Restricted by administrator", show_alert=True)
        try:
            _, chat_s, msg_s, sec_s = callback.data.split(":", 3)
            chat_id, msg_id, seconds = int(chat_s), int(msg_s), int(sec_s)
        except Exception:
            return await callback.answer("Invalid request", show_alert=True)

        await callback.answer("Generating sample…")
        status = await callback.message.reply(f"🎬 Generating **{seconds}s** sample…")
        work = None
        try:
            src_msg = await client.get_messages(chat_id, msg_id)
            if isinstance(src_msg, list):
                src_msg = src_msg[0] if src_msg else None
            if not src_msg or not _is_media_message(src_msg):
                return await status.edit_text("❌ Media not found or no longer available.")

            source = local_tg_stream_url(chat_id, msg_id)
            work = make_work_dir("sv_")
            out_path = os.path.join(work, "sample.mp4")
            await status.edit_text(f"✂️ Random mid→end {seconds}s sample via stream…")
            try:
                await generate_sample_video(source, seconds, out_path, region="middle_last")
            except Exception:
                await status.edit_text("⬇️ Stream cut failed — downloading once…")
                media_path = os.path.join(work, "input.bin")
                await download_message_media(client, src_msg, media_path)
                await generate_sample_video(media_path, seconds, out_path, region="middle_last")

            await status.edit_text("📤 Uploading sample…")
            await client.send_video(
                callback.message.chat.id,
                out_path,
                caption=f"🎬 Sample · **{seconds}s**",
                supports_streaming=True,
            )
            await status.edit_text(f"✅ Sample video (**{seconds}s**) sent.")
        except Exception as e:
            logger.exception("sv_callback failed")
            try:
                await status.edit_text(f"❌ Sample failed: `{e}`")
            except Exception:
                pass
        finally:
            cleanup_dir(work)

    @bot.on_message(filters.command("mi"))
    async def mi_command(client, message: Message):
        user = message.from_user
        if not user or user.is_bot:
            return
        if not _is_admin_user(user.id) and not await is_access_allowed(user.id):
            return await message.reply("🔒 This bot is restricted by the administrator.")
        _fsub_ok, invite_rows, body = await check_fsub_status(client, user.id)
        if not _fsub_ok:
            return await message.reply(
                body,
                reply_markup=_kb(invite_rows) if invite_rows else None,
            )
        target = message.reply_to_message
        args = (message.text or "").split(maxsplit=1)
        direct_url = args[1].strip() if len(args) > 1 else ""
        if direct_url and not direct_url.lower().startswith(("http://", "https://")):
            return await message.reply("❌ Send a valid downloadable HTTP/HTTPS URL.")
        if not direct_url and (not target or not _is_media_message(target)):
            return await message.reply(
                "📊 **MediaInfo**\n\n"
                "> Reply to Telegram media with `/mi`, or send `/mi https://example.com/file.mkv`.\n"
                "> Direct downloadable HTTP/HTTPS links are supported."
            )

        status = await message.reply(
            "🔍 **Extracting MediaInfo…**\n> " +
            ("Probing downloadable URL (no full download)." if direct_url else "Probing Telegram media via stream.")
        )
        work = None
        try:
            if direct_url:
                from urllib.parse import urlparse, unquote
                from app.utils.mediainfo_fmt import validate_download_url
                await validate_download_url(direct_url)
                source = direct_url
                raw_name = os.path.basename(urlparse(direct_url).path)
                name = unquote(raw_name) or "download"
                data = await extract_mediainfo(source)
            else:
                chat_id = target.chat.id
                msg_id = target.id
                source = local_tg_stream_url(chat_id, msg_id)
                try:
                    data = await extract_mediainfo(source)
                except Exception:
                    await status.edit_text("⬇️ Stream probe failed — downloading Telegram media once…")
                    work = make_work_dir("mi_")
                    media_path = os.path.join(work, "input.bin")
                    await download_message_media(client, target, media_path)
                    data = await extract_mediainfo(media_path)

                media = target.video or target.audio or target.document or target.animation
                name = getattr(media, "file_name", None) if media else None
                if not name and target.video:
                    name = "video"
                name = name or "file"

            name = name.replace("\n", " ").replace("\r", " ")[:180]

            body = format_output(data)
            header = f"📊 **MediaInfo for** `{name}`\n\n"
            full = header + f"```\n{body}\n```"
            if len(full) > 4000:
                bio = io.BytesIO(body.encode("utf-8"))
                bio.name = f"{name}.mediainfo.txt"
                await status.edit_text(
                    f"📊 **MediaInfo for** `{name}` is long — sending as file…"
                )
                await message.reply_document(
                    document=bio,
                    caption=f"📊 MediaInfo · `{name}`",
                )
            else:
                await status.edit_text(full)
        except Exception as e:
            logger.exception("mi_command failed")
            try:
                await status.edit_text(f"❌ **MediaInfo failed:** `{e}`")
            except Exception:
                pass
        finally:
            cleanup_dir(work)

    # ------------------------------------------------------------------
    # /button — Admin channel post builder with native Telegram colored buttons
    # ------------------------------------------------------------------
    _BTN_CFG_ID = "button_post_config"

    async def _save_button_draft(tok: str, draft: dict) -> None:
        _pending_button_posts[tok] = draft
        try:
            await db.site_settings.update_one(
                {"_id": f"btndraft:{tok}"},
                {"$set": {**draft, "updated_at": datetime.datetime.utcnow()}},
                upsert=True,
            )
        except Exception:
            pass

    async def _load_button_draft(tok: str) -> dict | None:
        d = _pending_button_posts.get(tok)
        if d:
            return d
        try:
            doc = await db.site_settings.find_one({"_id": f"btndraft:{tok}"})
            if doc:
                doc.pop("_id", None)
                _pending_button_posts[tok] = doc
                return doc
        except Exception:
            pass
        return None

    async def _delete_button_draft(tok: str) -> None:
        _pending_button_posts.pop(tok, None)
        try:
            await db.site_settings.delete_one({"_id": f"btndraft:{tok}"})
        except Exception:
            pass


    async def _get_button_config() -> dict:
        doc = await db.site_settings.find_one({"_id": _BTN_CFG_ID}) or {}
        cid = doc.get("channel_id")
        return {
            "channel_id": int(cid) if cid is not None else None,
            "channel_title": str(doc.get("channel_title") or (cid if cid is not None else "")),
            "channel_username": doc.get("channel_username") or None,
            "bold_enabled": bool(doc.get("bold_enabled", False)),
        }

    async def _save_button_config(
        channel_id: int | None,
        channel_title: str = "",
        channel_username: str | None = None,
        bold_enabled: bool | None = None,
    ) -> dict:
        cur = await _get_button_config()
        new_bold = cur["bold_enabled"] if bold_enabled is None else bool(bold_enabled)
        patch = {
            "channel_id": int(channel_id) if channel_id is not None else None,
            "channel_title": str(channel_title or ""),
            "channel_username": channel_username or None,
            "bold_enabled": new_bold,
        }
        await db.site_settings.update_one({"_id": _BTN_CFG_ID}, {"$set": patch}, upsert=True)
        return patch

    def _button_panel_text_kb(cfg: dict) -> tuple[str, InlineKeyboardMarkup]:
        cid = cfg.get("channel_id")
        if cid:
            ch_label = html.escape(cfg.get("channel_title") or str(cid))
            uname = f" (@{html.escape(cfg['channel_username'])})" if cfg.get("channel_username") else ""
            ch_line = f"{ch_label}{uname} (<code>{cid}</code>)"
        else:
            ch_line = "<i>Not set</i>"
        bold_on = bool(cfg.get("bold_enabled"))
        text = (
            "🎛️ <b>Button Post Settings</b>\n\n"
            f"• <b>Post Channel:</b> {ch_line}\n"
            f"• <b>Font Bold:</b> {'✅ ON' if bold_on else '❌ OFF'}\n\n"
            "💡 <i>Reply to any photo or message with</i> <code>/button</code> <i>to attach colored URL buttons and post to your channel.</i>"
        )
        rows = [
            [
                build_button("📢 Post Channel", callback_data="btnpanel:channel", style="primary"),
                build_button(
                    "🔤 Font" + (" (Bold ✅)" if bold_on else ""),
                    callback_data="btnpanel:font",
                    style="success" if bold_on else "primary",
                ),
            ]
        ]
        if cid:
            rows.append([build_button("🗑️ Clear Post Channel", callback_data="btnpanel:clear_channel", style="danger")])
        return text, _kb(rows)

    def _button_font_text_kb(cfg: dict) -> tuple[str, InlineKeyboardMarkup]:
        bold_on = bool(cfg.get("bold_enabled"))
        text = (
            "🔤 <b>Button Post Font Settings</b>\n\n"
            f"• <b>Bold Text:</b> {'✅ Enabled' if bold_on else '❌ Disabled'}\n\n"
            "When <b>Bold</b> is enabled, posted message text/captions are automatically formatted in <b>bold</b>."
        )
        rows = [
            [
                build_button(
                    "🅱️ Bold: ON ✅" if bold_on else "🅱️ Bold: OFF",
                    callback_data="btnpanel:toggle_bold", style="success" if bold_on else "primary",
                )
            ],
            [build_button("⬅️ Back", callback_data="btnpanel:home", style="primary")],
        ]
        return text, _kb(rows)


    @bot.on_message(filters.command("button") & filters.private)
    async def button_cmd(client, message: Message):
        user = message.from_user
        if not user or not _is_admin_user(user.id):
            return await message.reply("🚫 Admins only.")

        cfg = await _get_button_config()
        replied = message.reply_to_message
        if replied:
            if not cfg.get("channel_id"):
                _awaiting_button.pop(user.id, None)
                return await message.reply(
                    "⚠️ <b>Post Channel is not set!</b>\nPlease set a Post Channel first using the button below, then reply with <code>/button</code> again.",
                    reply_markup=_kb([
                        [
                            build_button("📢 Post Channel", callback_data="btnpanel:channel", style="primary"),
                            build_button("🔤 Font", callback_data="btnpanel:font", style="primary"),
                        ]
                    ]),
                    parse_mode=ParseMode.HTML,
                )

            media_type = None
            file_id = None
            if getattr(replied, "photo", None):
                media_type = "photo"
                file_id = replied.photo.file_id
            elif getattr(replied, "video", None):
                media_type = "video"
                file_id = replied.video.file_id
            elif getattr(replied, "document", None):
                media_type = "document"
                file_id = replied.document.file_id
            elif getattr(replied, "animation", None):
                media_type = "animation"
                file_id = replied.animation.file_id

            raw_content = getattr(replied, "caption", None) or getattr(replied, "text", None) or ""
            if not media_type and not raw_content.strip():
                return await message.reply("❌ Replied message has no text or supported media (photo/video/document/animation).")

            _awaiting_button[user.id] = {
                "step": "buttons",
                "media_type": media_type,
                "file_id": file_id,
                "text": raw_content,
            }
            return await message.reply(
                "🔘 <b>Send Buttons &amp; URLs in this format:</b>\n\n"
                "<code>B1{blue}: BUTTON NAME : https://example.com</code>\n"
                "<code>B2{green}: BUTTON NAME : https://example.com</code>\n\n"
                "<b>Row placement (optional):</b>\n"
                "<code>B1{blue}: BUTTON 1 : https://example.com -r1</code>\n"
                "<code>B2{green}: BUTTON 2 : https://example.com -r1</code>\n"
                "<code>B3{red}: BUTTON 3 : https://example.com -r2</code>\n\n"
                "• <b>Colors:</b> <code>{blue}</code>, <code>{green}</code>, <code>{red}</code> (or omit for default)\n"
                "• Same <code>-r1</code> puts buttons side-by-side on Row 1; <code>-r2</code> goes below on Row 2.\n"
                "• Send <code>/cancel</code> to abort.",
                parse_mode=ParseMode.HTML,
            )

        try:
            text, kb = _button_panel_text_kb(cfg)
            rows_dict = [
                [
                    {"text": "📢 Post Channel", "callback_data": "btnpanel:channel", "style": "primary"},
                    {"text": "🔤 Font" + (" (Bold ✅)" if cfg.get("bold_enabled") else ""), "callback_data": "btnpanel:font", "style": "success" if cfg.get("bold_enabled") else "primary"},
                ]
            ]
            if cfg.get("channel_id"):
                rows_dict.append([{"text": "🗑️ Clear Post Channel", "callback_data": "btnpanel:clear_channel", "style": "danger"}])
            ok_api, _, _ = await _send_bot_api_colored(
                settings.BOT_TOKEN, message.chat.id, text=text, button_rows=rows_dict, parse_mode="HTML"
            )
            if not ok_api:
                await message.reply(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.exception("button_cmd failed")
            await message.reply(f"❌ /button error: {exc}")

    @bot.on_callback_query(filters.regex(r"^btnpanel:"))
    async def button_panel_cb(client, cq: CallbackQuery):
        try:
            await _button_panel_cb_inner(client, cq)
        except Exception as exc:
            logger.exception("button_panel_cb failed")
            try:
                await cq.answer(f"❌ Error: {str(exc)[:180]}", show_alert=True)
            except Exception:
                pass

    async def _button_panel_cb_inner(client, cq: CallbackQuery):
        user = cq.from_user
        if not user or not _is_admin_user(user.id):
            return await cq.answer("🚫 Admins only.", show_alert=True)
        action = (cq.data or "").split(":", 1)[1]
        cfg = await _get_button_config()

        if action == "home":
            _awaiting_button.pop(user.id, None)
            text, kb = _button_panel_text_kb(cfg)
            rows_dict = [
                [
                    {"text": "📢 Post Channel", "callback_data": "btnpanel:channel", "style": "primary"},
                    {"text": "🔤 Font" + (" (Bold ✅)" if cfg.get("bold_enabled") else ""), "callback_data": "btnpanel:font", "style": "success" if cfg.get("bold_enabled") else "primary"},
                ]
            ]
            if cfg.get("channel_id"):
                rows_dict.append([{"text": "🗑️ Clear Post Channel", "callback_data": "btnpanel:clear_channel", "style": "danger"}])
            ok_api, _, _ = await _send_bot_api_colored(
                settings.BOT_TOKEN,
                cq.message.chat.id,
                text=text,
                button_rows=rows_dict,
                parse_mode="HTML",
                edit_message_id=cq.message.id,
            )
            if not ok_api:
                await cq.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return await cq.answer()

        if action == "font":
            text, kb = _button_font_text_kb(cfg)
            bold_on = bool(cfg.get("bold_enabled"))
            ok_api, _, _ = await _send_bot_api_colored(
                settings.BOT_TOKEN,
                cq.message.chat.id,
                text=text,
                button_rows=[
                    [{"text": "🅱️ Bold: ON ✅" if bold_on else "🅱️ Bold: OFF", "callback_data": "btnpanel:toggle_bold", "style": "success" if bold_on else "primary"}],
                    [{"text": "⬅️ Back", "callback_data": "btnpanel:home", "style": "primary"}],
                ],
                parse_mode="HTML",
                edit_message_id=cq.message.id,
            )
            if not ok_api:
                await cq.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return await cq.answer()

        if action == "toggle_bold":
            new_cfg = await _save_button_config(
                cfg.get("channel_id"),
                cfg.get("channel_title", ""),
                cfg.get("channel_username"),
                bold_enabled=not bool(cfg.get("bold_enabled")),
            )
            text, kb = _button_font_text_kb(new_cfg)
            bold_on = bool(new_cfg.get("bold_enabled"))
            ok_api, _, _ = await _send_bot_api_colored(
                settings.BOT_TOKEN,
                cq.message.chat.id,
                text=text,
                button_rows=[
                    [{"text": "🅱️ Bold: ON ✅" if bold_on else "🅱️ Bold: OFF", "callback_data": "btnpanel:toggle_bold", "style": "success" if bold_on else "primary"}],
                    [{"text": "⬅️ Back", "callback_data": "btnpanel:home", "style": "primary"}],
                ],
                parse_mode="HTML",
                edit_message_id=cq.message.id,
            )
            if not ok_api:
                await cq.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return await cq.answer("Bold enabled ✅" if bold_on else "Bold disabled")

        if action == "clear_channel":
            new_cfg = await _save_button_config(None, "", None, bold_enabled=cfg.get("bold_enabled"))
            text, kb = _button_panel_text_kb(new_cfg)
            await cq.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return await cq.answer("Post channel cleared")

        if action == "channel":
            _awaiting_button[user.id] = {"step": "channel"}
            await cq.message.reply(
                "📢 <b>Set Post Channel</b>\n\n"
                "Send the channel ID (e.g. <code>-1001234567890</code>), <code>@username</code>, <code>https://t.me/...</code>, or forward a message from the channel.\n"
                "<i>Bot admin &amp; post permissions will be verified before saving.</i>\n\n"
                "Send <code>/cancel</code> to abort.",
                parse_mode=ParseMode.HTML,
            )
            return await cq.answer()

        if action.startswith("confirm_post:"):
            from app.utils.autoupdate import verify_channel_post_permission
            tok = action.split(":", 1)[1]
            draft = await _load_button_draft(tok)
            if not draft or draft.get("user_id") != user.id:
                return await cq.answer("⚠️ Draft expired. Reply to the message with /button again.", show_alert=True)
            cid = cfg.get("channel_id")
            if not cid:
                return await cq.answer("⚠️ Post Channel is not configured. Run /button to set it first.", show_alert=True)

            try:
                await cq.answer("Posting to channel…")
            except Exception:
                pass
            try:
                await cq.message.edit_text("📤 Verifying channel permissions &amp; posting…", parse_mode=ParseMode.HTML)
            except Exception:
                pass
            ok, info, perm_err = await verify_channel_post_permission(client, cid)
            if not ok:
                return await cq.message.edit_text(
                    f"❌ <b>Cannot post to channel:</b> {html.escape(perm_err)}",
                    reply_markup=_kb([
                        [build_button("🔄 Retry Post", callback_data=f"btnpanel:confirm_post:{tok}", style="success")],
                        [build_button("❌ Cancel", callback_data=f"btnpanel:cancel_post:{tok}", style="danger")],
                    ]),
                    parse_mode=ParseMode.HTML,
                )

            raw_txt = str(draft.get("text") or "")
            escaped_txt = html.escape(raw_txt) if raw_txt else ""
            post_text = f"<b>{escaped_txt}</b>" if (cfg.get("bold_enabled") and escaped_txt) else escaped_txt

            sent_ok, res, send_err = await _send_bot_api_colored(
                settings.BOT_TOKEN,
                cid,
                text=post_text,
                media_type=draft.get("media_type"),
                file_id=draft.get("file_id"),
                button_rows=draft.get("rows") or [],
                parse_mode="HTML",
            )
            if not sent_ok and draft.get("media_type") and draft.get("file_id") and "wrong file identifier" in send_err.lower():
                try:
                    import tempfile as _tf_mod
                    with _tf_mod.TemporaryDirectory() as _td:
                        dl_path = await client.download_media(draft["file_id"], file_name=_td + "/media.bin")
                        if dl_path:
                            import httpx as _hx
                            mtype = str(draft["media_type"]).lower()
                            api_method = {"photo": "sendPhoto", "video": "sendVideo", "document": "sendDocument", "animation": "sendAnimation"}.get(mtype, "sendDocument")
                            from app.utils.button_build import serialize_inline_keyboard
                            import json as _json_mod
                            ikb = serialize_inline_keyboard(draft.get("rows") or [])
                            form_data = {"chat_id": str(cid), "parse_mode": "HTML"}
                            if post_text:
                                form_data["caption"] = (post_text[:1020] + "...") if len(post_text) > 1024 else post_text
                            if ikb:
                                form_data["reply_markup"] = _json_mod.dumps({"inline_keyboard": ikb})
                            with open(dl_path, "rb") as mf:
                                async with _hx.AsyncClient(timeout=60.0) as hc:
                                    r_up = await hc.post(f"https://api.telegram.org/bot{settings.BOT_TOKEN}/{api_method}", data=form_data, files={mtype: mf})
                                    d_up = r_up.json()
                            if d_up.get("ok"):
                                sent_ok = True
                                res = d_up.get("result") or {}
                            else:
                                send_err = str(d_up.get("description") or send_err)
                except Exception as _up_exc:
                    send_err = f"{send_err} ({_up_exc})"
            if not sent_ok:
                return await cq.message.edit_text(
                    f"❌ <b>Failed to post:</b> {html.escape(send_err)}",
                    reply_markup=_kb([
                        [build_button("🔄 Retry Post", callback_data=f"btnpanel:confirm_post:{tok}", style="success")],
                        [build_button("❌ Cancel", callback_data=f"btnpanel:cancel_post:{tok}", style="danger")],
                    ]),
                    parse_mode=ParseMode.HTML,
                )

            await _delete_button_draft(tok)
            msg_id = (res or {}).get("message_id")
            uname = cfg.get("channel_username")
            link_line = ""
            if msg_id and uname:
                link_line = f"\n🔗 <a href=\"https://t.me/{html.escape(uname)}/{msg_id}\">View Channel Post</a>"
            return await cq.message.edit_text(
                f"✅ <b>Posted to {html.escape(cfg.get('channel_title') or str(cid))}!</b>{link_line}",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )

        if action.startswith("edit_buttons:"):
            tok = action.split(":", 1)[1]
            draft = await _load_button_draft(tok)
            await _delete_button_draft(tok)
            if not draft or draft.get("user_id") != user.id:
                return await cq.answer("⚠️ Draft expired.", show_alert=True)
            _awaiting_button[user.id] = {
                "step": "buttons",
                "media_type": draft.get("media_type"),
                "file_id": draft.get("file_id"),
                "text": draft.get("text") or "",
            }
            await cq.answer()
            return await cq.message.edit_text(
                "✏️ <b>Send updated Buttons &amp; URLs:</b>\n\n"
                "<code>B1{blue}: BUTTON NAME : https://example.com -r1</code>\n"
                "<code>B2{green}: BUTTON NAME : https://example.com -r1</code>\n"
                "<code>B3{red}: BUTTON NAME : https://example.com -r2</code>\n\n"
                "Send <code>/cancel</code> to abort.",
                parse_mode=ParseMode.HTML,
            )

        if action.startswith("cancel_post:"):
            tok = action.split(":", 1)[1]
            await _delete_button_draft(tok)
            await cq.answer("Cancelled")
            return await cq.message.edit_text("❌ Post cancelled.", parse_mode=ParseMode.HTML)

    async def _handle_button_text_input(client, message: Message, user):
        from app.utils.autoupdate import verify_channel_post_permission
        state = _awaiting_button.pop(user.id, None)
        if not state:
            return
        raw = (message.text or "").strip()
        if raw.lower() in ("/cancel", "cancel"):
            return await message.reply("Cancelled.")

        step = state.get("step")
        if step == "channel":
            fwd_chat = getattr(message, "forward_from_chat", None)
            chat_ref = None
            if fwd_chat and getattr(fwd_chat, "id", None):
                chat_ref = int(fwd_chat.id)
            else:
                tok = raw.split()[0].strip() if raw else ""
                if "t.me/" in tok:
                    part = tok.split("t.me/", 1)[1].split("/", 1)[0].split("?", 1)[0]
                    if part and not part.startswith("+"):
                        tok = "@" + part.lstrip("@")
                if tok.lstrip("-").isdigit():
                    chat_ref = int(tok)
                elif tok:
                    chat_ref = tok if tok.startswith("@") else ("@" + tok)

            if not chat_ref:
                _awaiting_button[user.id] = state
                return await message.reply("❌ Invalid channel. Send <code>-100...</code> ID, <code>@username</code>, or forward a channel message (or /cancel):", parse_mode=ParseMode.HTML)

            status = await message.reply("🔍 Checking bot admin &amp; post permissions in channel…", parse_mode=ParseMode.HTML)
            ok, info, err = await verify_channel_post_permission(client, chat_ref)
            if not ok or not info:
                _awaiting_button[user.id] = state
                return await status.edit_text(
                    f"❌ <b>Permission check failed — channel NOT saved</b>\n\n{html.escape(err)}\n\nMake sure the bot is an <b>Administrator</b> with <b>Post Messages</b> permission, then send the channel ID again (or /cancel).",
                    parse_mode=ParseMode.HTML,
                )

            cfg = await _get_button_config()
            new_cfg = await _save_button_config(
                info["chat_id"],
                info["title"],
                info.get("username"),
                bold_enabled=cfg.get("bold_enabled"),
            )
            text, kb = _button_panel_text_kb(new_cfg)
            return await status.edit_text(
                f"✅ <b>Post Channel Saved:</b> {html.escape(info['title'])} (<code>{info['chat_id']}</code>)\n\n" + text,
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )

        if step == "buttons":
            rows, err_msg = _parse_button_lines(raw)
            if err_msg:
                _awaiting_button[user.id] = state
                return await message.reply(f"❌ {err_msg}\n\nPlease fix and send again (or /cancel):", parse_mode=ParseMode.HTML)

            cfg = await _get_button_config()
            cid = cfg.get("channel_id")
            if not cid:
                return await message.reply(
                    "❌ Post Channel is not set. Run /button to set it first.",
                    reply_markup=_kb([[build_button("📢 Set Post Channel", callback_data="btnpanel:channel", style="primary")]]),
                )

            raw_txt = str(state.get("text") or "")
            escaped_txt = html.escape(raw_txt) if raw_txt else ""
            post_text = f"<b>{escaped_txt}</b>" if (cfg.get("bold_enabled") and escaped_txt) else escaped_txt

            # 1. Send live preview with the actual colored buttons to the admin's chat
            prev_ok, _, prev_err = await _send_bot_api_colored(
                settings.BOT_TOKEN,
                message.chat.id,
                text=post_text,
                media_type=state.get("media_type"),
                file_id=state.get("file_id"),
                button_rows=rows,
                parse_mode="HTML",
            )
            if not prev_ok:
                _awaiting_button[user.id] = state
                return await message.reply(f"❌ <b>Preview failed:</b> {html.escape(prev_err)}", parse_mode=ParseMode.HTML)

            # 2. Store draft and show Post / Edit / Cancel controls
            tok = generate_short_code(10)
            await _save_button_draft(tok, {
                "user_id": user.id,
                "media_type": state.get("media_type"),
                "file_id": state.get("file_id"),
                "text": raw_txt,
                "rows": rows,
            })
            ch_title = html.escape(cfg.get("channel_title") or str(cid))
            font_lbl = "Bold ✅" if cfg.get("bold_enabled") else "Normal"
            return await message.reply(
                f"👀 <b>Post Preview Ready</b>\n"
                f"• <b>Target Channel:</b> {ch_title} (<code>{cid}</code>)\n"
                f"• <b>Font:</b> {font_lbl}\n"
                f"• <b>Button Rows:</b> {len(rows)}\n\n"
                f"Tap <b>Post to Channel</b> to publish it now.",
                reply_markup=_kb([
                    [build_button("✅ Post to Channel", callback_data=f"btnpanel:confirm_post:{tok}", style="success")],
                    [
                        build_button("✏️ Edit Buttons", callback_data=f"btnpanel:edit_buttons:{tok}", style="primary"),
                        build_button("❌ Cancel", callback_data=f"btnpanel:cancel_post:{tok}", style="danger"),
                    ],
                ]),
                parse_mode=ParseMode.HTML,
            )

    # ── /automation command: multi-channel caption-only anime auto-updater ──
    try:
        from app.automation import register_automation_handlers

        async def _auto_get_base_url():
            rt = await db.site_settings.find_one({"_id": "runtime"}) or {}
            return (
                rt.get("watch_base_url")
                or rt.get("public_base_url")
                or settings.BASE_URL
                or ""
            )

        register_automation_handlers(
            bot,
            db=db,
            files_col=files_col,
            is_admin_user=_is_admin_user,
            generate_short_code=generate_short_code,
            file_metadata_cls=FileMetadata,
            get_public_base_url=_auto_get_base_url,
            admin_ids=lambda: list({
                *(getattr(settings, "admin_list", None) or []),
                *_runtime_admin_cache,
                *([getattr(settings, "OWNER_ID", 0)] if getattr(settings, "OWNER_ID", 0) else []),
            }),
        )
    except Exception as _auto_exc:
        logger.exception("Failed to register /automation handlers: %s", _auto_exc)

    # ── /edutbuttons (alias /editbuttons): view & delete catalog page groups via bot ──
    try:
        from app.editbuttons import register_editbuttons_handlers

        register_editbuttons_handlers(
            bot,
            db=db,
            is_admin_user=_is_admin_user,
        )
    except Exception as _eb_exc:
        logger.exception("Failed to register /edutbuttons handlers: %s", _eb_exc)

    # ── /gofile [api_token|clear]: configure GoFile API token for instant refresh ──
    try:
        from app.utils.gofile import register_gofile_command

        register_gofile_command(
            bot,
            db=db,
            is_admin_user=_is_admin_user,
        )
    except Exception as _gf_exc:
        logger.exception("Failed to register /gofile command: %s", _gf_exc)



