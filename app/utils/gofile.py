"""GoFile link resolver, dynamic X-Website-Token, rate-limit backoff & /gofile command (v196).

Supports public GoFile share links such as:
    https://gofile.io/d/KaIcv8vA
    https://gofile.io/d/mnK6TpNw

Token priority:
    1. Admin-configured token saved via `/gofile <api_token>` (MongoDB db.site_settings _id="gofile")
    2. `GOFILE_API_TOKEN` environment variable
    3. Automatic guest account token from `POST https://api.gofile.io/accounts` (cached 12h)

Dynamic X-Website-Token:
    sha256(f"{user_agent}::{language}::{account_token}::{time_window}::{salt}")
    where time_window = int(time.time() // 14400).
    Overridable via env vars: GOFILE_USER_AGENT, GOFILE_LANGUAGE, GOFILE_WT_SALT.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_DEFAULT_LANG = "en-US"
_DEFAULT_WT_SALT = "gf2026x"
_WT_FALLBACK_STATIC = "4fd6sg89d7s6"
_GOFILE_ID_RE = re.compile(r"^/d/([A-Za-z0-9_-]{4,32})(?:/|$)")
_VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".flv")

_CACHE: dict[str, Any] = {
    "token": None,
    "token_at": 0.0,
    "db_token": None,
    "db_token_at": 0.0,
    "wt_static": None,
    "wt_static_at": 0.0,
    "rl_until": 0.0,
}

_REFRESH_LOCKS: dict[str, asyncio.Lock] = {}


def _get_ua() -> str:
    return (os.environ.get("GOFILE_USER_AGENT") or _DEFAULT_UA).strip()


def _get_lang() -> str:
    return (os.environ.get("GOFILE_LANGUAGE") or _DEFAULT_LANG).strip()


def _get_wt_salt() -> str:
    return (os.environ.get("GOFILE_WT_SALT") or _DEFAULT_WT_SALT).strip()


def generate_website_token(
    account_token: str,
    *,
    user_agent: Optional[str] = None,
    language: Optional[str] = None,
    salt: Optional[str] = None,
    tw_offset: int = 0,
    now_ts: Optional[float] = None,
) -> str:
    """Compute GoFile's dynamic SHA-256 X-Website-Token."""
    ua = user_agent or _get_ua()
    lang = language or _get_lang()
    s = salt or _get_wt_salt()
    ts = float(now_ts if now_ts is not None else time.time())
    tw = int(ts // 14400) + int(tw_offset)
    raw = f"{ua}::{lang}::{account_token}::{tw}::{s}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _get_refresh_lock(key: str) -> asyncio.Lock:
    lk = _REFRESH_LOCKS.get(key)
    if lk is None:
        lk = asyncio.Lock()
        _REFRESH_LOCKS[key] = lk
    return lk


def mask_token(token: str) -> str:
    t = str(token or "").strip()
    if not t:
        return "(none)"
    if len(t) <= 8:
        return t[:2] + "***" + t[-2:]
    return t[:4] + "…" + t[-4:]


def set_runtime_gofile_token(token: Optional[str]) -> None:
    """Update cached DB token immediately when admin runs /gofile <token> or /gofile clear."""
    clean = str(token or "").strip() or None
    _CACHE["db_token"] = clean
    _CACHE["db_token_at"] = time.monotonic()
    _CACHE["token"] = None
    _CACHE["token_at"] = 0.0
    _CACHE["rl_until"] = 0.0


async def load_saved_gofile_token(db=None, *, force: bool = False) -> Optional[str]:
    """Load GoFile API token saved via /gofile in MongoDB (cached 60s)."""
    now = time.monotonic()
    if not force and _CACHE["db_token_at"] > 0 and (now - _CACHE["db_token_at"]) < 60.0:
        return _CACHE["db_token"]
    if db is None:
        return _CACHE["db_token"]
    try:
        doc = await db.site_settings.find_one({"_id": "gofile"})
        tok = str((doc or {}).get("api_token") or "").strip() or None
        _CACHE["db_token"] = tok
        _CACHE["db_token_at"] = now
        return tok
    except Exception as exc:
        logger.debug("gofile: failed loading saved token: %s", exc)
        return _CACHE["db_token"]


def extract_gofile_content_id(url: str) -> Optional[str]:
    """Return GoFile content ID from URL like https://gofile.io/d/KaIcv8vA, or None."""
    raw = str(url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower().split(":")[0]
        if host not in ("gofile.io", "www.gofile.io"):
            return None
        m = _GOFILE_ID_RE.match(parsed.path or "")
        return m.group(1) if m else None
    except Exception:
        return None


def is_gofile_url(url: str) -> bool:
    return extract_gofile_content_id(url) is not None


async def _get_legacy_static_wt(client: httpx.AsyncClient) -> str:
    now = time.monotonic()
    if _CACHE["wt_static"] and (now - _CACHE["wt_static_at"]) < 21600:
        return str(_CACHE["wt_static"])
    ua = _get_ua()
    for js_url in (
        "https://gofile.io/dist/js/config.js",
        "https://gofile.io/dist/js/global.js",
    ):
        try:
            r = await client.get(js_url, headers={"User-Agent": ua})
            if r.status_code == 200 and r.text:
                m = re.search(r'appdata\.wt\s*=\s*["\']([^"\']+)["\']', r.text)
                if not m:
                    m = re.search(r'["\']wt["\']\s*:\s*["\']([A-Za-z0-9_-]{6,32})["\']', r.text)
                if m:
                    _CACHE["wt_static"] = m.group(1)
                    _CACHE["wt_static_at"] = now
                    return str(_CACHE["wt_static"])
        except Exception:
            continue
    _CACHE["wt_static"] = _WT_FALLBACK_STATIC
    _CACHE["wt_static_at"] = now
    return _WT_FALLBACK_STATIC


def _retry_after_seconds(resp: Optional[httpx.Response], attempt: int) -> float:
    if resp is not None:
        ra = (resp.headers.get("retry-after") or "").strip()
        if ra.isdigit():
            return min(8.0, max(1.0, float(ra)))
    return min(6.0, 1.5 * (2 ** attempt) + random.uniform(0.2, 0.7))


async def _get_account_token(
    client: httpx.AsyncClient,
    *,
    db=None,
    explicit_token: str = "",
    force_new_guest: bool = False,
) -> tuple[Optional[str], bool, str]:
    """Return (token, is_custom_token, error_msg)."""
    tok = (explicit_token or "").strip()
    if tok:
        return tok, True, ""
    db_tok = await load_saved_gofile_token(db)
    if db_tok:
        return db_tok, True, ""
    env_tok = (os.environ.get("GOFILE_API_TOKEN") or "").strip()
    if env_tok:
        return env_tok, True, ""

    now = time.monotonic()
    if not force_new_guest and _CACHE["token"] and (now - _CACHE["token_at"]) < 43200:  # 12h cache
        return str(_CACHE["token"]), False, ""

    ua = _get_ua()
    last_err = "Could not obtain GoFile guest token."
    for attempt in range(3):
        try:
            r = await client.post(
                "https://api.gofile.io/accounts",
                headers={"User-Agent": ua, "Accept": "application/json"},
            )
            if r.status_code == 429 or "rateLimit" in (r.text or ""):
                _CACHE["rl_until"] = time.monotonic() + 30.0
                last_err = "GoFile rate-limited guest account creation (error-rateLimit)."
                if attempt < 2:
                    await asyncio.sleep(_retry_after_seconds(r, attempt))
                    continue
                return None, False, last_err
            data = r.json() if r.content else {}
            if r.status_code == 200 and data.get("status") == "ok":
                new_tok = str((data.get("data") or {}).get("token") or "").strip()
                if new_tok:
                    _CACHE["token"] = new_tok
                    _CACHE["token_at"] = time.monotonic()
                    return new_tok, False, ""
            last_err = f"GoFile token error: {data.get('status') or f'HTTP {r.status_code}'}"
        except Exception as exc:
            last_err = f"GoFile token request failed ({type(exc).__name__})."
        if attempt < 2:
            await asyncio.sleep(_retry_after_seconds(None, attempt))
    return None, False, last_err


def _is_video_item(item: dict[str, Any]) -> bool:
    name = str(item.get("name") or "").lower()
    mime = str(item.get("mimetype") or item.get("mimeType") or "").lower()
    return mime.startswith("video/") or name.endswith(_VIDEO_EXTS)


def _extract_files_from_data(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect direct downloadable file entries from GoFile API content payload."""
    out: list[dict[str, Any]] = []
    if not isinstance(data, dict):
        return out

    def _visit(node: dict[str, Any]):
        if not isinstance(node, dict):
            return
        ntype = str(node.get("type") or "").lower()
        link = str(node.get("link") or "").strip()
        if ntype == "file" and link.startswith(("http://", "https://")):
            out.append({
                "id": str(node.get("id") or ""),
                "name": str(node.get("name") or "video.mp4"),
                "size": int(node.get("size") or 0),
                "mime_type": str(node.get("mimetype") or node.get("mimeType") or "video/mp4"),
                "direct_url": link,
                "md5": str(node.get("md5") or ""),
            })
            return
        children = node.get("children")
        if isinstance(children, dict):
            for child in children.values():
                _visit(child)
        elif isinstance(children, list):
            for child in children:
                _visit(child)

    _visit(data)
    out.sort(key=lambda x: (0 if _is_video_item(x) else 1, -int(x.get("size") or 0)))
    return out


async def resolve_gofile_link(
    url: str,
    *,
    db=None,
    password: str = "",
    api_token: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Validate a GoFile share link and extract direct download URL(s) + streaming headers."""
    content_id = extract_gofile_content_id(url)
    if not content_id:
        return {"ok": False, "error": "Invalid GoFile link format (expected https://gofile.io/d/<id>)."}

    share_url = f"https://gofile.io/d/{content_id}"
    ua = _get_ua()
    lang = _get_lang()
    params: dict[str, str] = {
        "cache": "true",
        "contentFilter": "",
        "page": "1",
        "pageSize": "1000",
        "sortField": "name",
        "sortDirection": "1",
    }
    if password:
        params["password"] = hashlib.sha256(password.encode("utf-8")).hexdigest()

    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
        token, is_custom, tok_err = await _get_account_token(
            client,
            db=db,
            explicit_token=api_token,
            force_new_guest=False,
        )
        if not token:
            hint = " Set your own token with /gofile <api_token> to bypass guest rate limits." if "rateLimit" in tok_err else ""
            return {"ok": False, "error": f"{tok_err}{hint}"}

        # Try: (0) current dynamic WT, (1) previous 4h window WT, (2) legacy static WT
        last_err = "Could not resolve GoFile content."
        wt_candidates = [
            ("dyn0", generate_website_token(token, user_agent=ua, language=lang, tw_offset=0)),
            ("dyn-1", generate_website_token(token, user_agent=ua, language=lang, tw_offset=-1)),
            ("static", None),
        ]

        for label, wt_val in wt_candidates:
            if wt_val is None:
                wt_val = await _get_legacy_static_wt(client)

            headers = {
                "User-Agent": ua,
                "Authorization": f"Bearer {token}",
                "X-Website-Token": wt_val,
                "X-BL": lang,
                "Accept": "*/*",
                "Origin": "https://gofile.io",
                "Referer": "https://gofile.io/",
            }

            for rl_attempt in range(3):
                try:
                    r = await client.get(
                        f"https://api.gofile.io/contents/{content_id}",
                        params=params,
                        headers=headers,
                    )
                except Exception as exc:
                    last_err = f"GoFile API unreachable ({type(exc).__name__})."
                    if rl_attempt < 2:
                        await asyncio.sleep(_retry_after_seconds(None, rl_attempt))
                        continue
                    return {"ok": False, "error": last_err}

                try:
                    payload = r.json()
                except Exception:
                    last_err = f"Unexpected GoFile response (HTTP {r.status_code})."
                    break

                status = str(payload.get("status") or "")
                if status == "ok":
                    files = _extract_files_from_data(payload.get("data") or {})
                    if not files:
                        return {"ok": False, "error": "No downloadable files found inside this GoFile link."}
                    stream_headers = {
                        "Cookie": f"accountToken={token}",
                        "Referer": "https://gofile.io/",
                        "User-Agent": ua,
                    }
                    return {
                        "ok": True,
                        "content_id": content_id,
                        "share_url": share_url,
                        "token": token,
                        "used_custom_token": is_custom,
                        "wt_mode": label,
                        "headers": stream_headers,
                        "primary": files[0],
                        "files": files,
                    }

                if status == "error-rateLimit" or r.status_code == 429:
                    _CACHE["rl_until"] = time.monotonic() + 20.0
                    last_err = (
                        "GoFile error: error-rateLimit (guest IP temporarily rate-limited by GoFile). "
                        "Wait 1–2 minutes or set an API token via /gofile <api_token>."
                    )
                    if rl_attempt < 2:
                        await asyncio.sleep(_retry_after_seconds(r, rl_attempt))
                        continue
                    return {"ok": False, "error": last_err}

                if status == "error-passwordRequired":
                    return {"ok": False, "error": "GoFile link is password-protected."}
                if status == "error-passwordWrong":
                    return {"ok": False, "error": "GoFile password is incorrect."}
                if status in ("error-notFound", "error-notPublic"):
                    return {"ok": False, "error": f"GoFile link is dead or private ({status})."}

                if status == "error-notPremium":
                    last_err = (
                        "GoFile rejected website token (error-notPremium). "
                        "Set GOFILE_WT_SALT env or configure /gofile <api_token>."
                    )
                    break  # Try next WT candidate

                if status == "error-token" and not is_custom:
                    # Guest token rejected — refresh once
                    new_tok, _, _ = await _get_account_token(client, db=db, force_new_guest=True)
                    if new_tok:
                        token = new_tok
                        headers["Authorization"] = f"Bearer {token}"
                        headers["X-Website-Token"] = generate_website_token(token, user_agent=ua, language=lang)
                        continue
                last_err = f"GoFile error: {status or f'HTTP {r.status_code}'}"
                break

        return {"ok": False, "error": last_err}


async def _is_direct_url_alive(url: str, headers: Optional[dict[str, Any]] = None, timeout: float = 8.0) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    req_hdrs = {str(k): str(v) for k, v in (headers or {}).items() if k and v}
    req_hdrs.setdefault("User-Agent", _get_ua())
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            r = await client.head(url, headers=req_hdrs)
            if r.status_code in (403, 405, 501):
                async with client.stream("GET", url, headers={**req_hdrs, "Range": "bytes=0-0"}) as gr:
                    st = gr.status_code
                    ct = str(gr.headers.get("content-type") or "").lower()
                    return st < 400 and not ct.startswith("text/html")
            ct = str(r.headers.get("content-type") or "").lower()
            return r.status_code < 400 and not ct.startswith("text/html")
    except Exception:
        return False


async def refresh_gofile_file_doc(
    file_data: Optional[dict[str, Any]],
    *,
    db=None,
    files_col=None,
    force: bool = False,
) -> tuple[Optional[dict[str, Any]], bool]:
    """Ensure a GoFile-backed file_data dict has a live, non-expired direct download URL."""
    if not file_data or file_data.get("source_type") != "gofile":
        return file_data, False
    share_url = str(file_data.get("gofile_share_url") or "").strip()
    if not share_url:
        return file_data, False

    cur_url = str(file_data.get("external_url") or "").strip()
    cur_hdrs = file_data.get("external_headers") if isinstance(file_data.get("external_headers"), dict) else {}

    if not force and await _is_direct_url_alive(cur_url, cur_hdrs):
        return file_data, False

    lock_key = f"{share_url}:{file_data.get('gofile_file_id') or ''}"
    async with _get_refresh_lock(lock_key):
        short_code = str(file_data.get("short_code") or "")
        if files_col is not None and short_code and not force:
            try:
                latest = await files_col.find_one({"short_code": short_code})
                if latest and latest.get("external_url") and latest.get("external_url") != cur_url:
                    if await _is_direct_url_alive(str(latest["external_url"]), latest.get("external_headers")):
                        return latest, True
            except Exception:
                pass

        gf = await resolve_gofile_link(share_url, db=db)
        if not gf.get("ok"):
            logger.warning("gofile: instant refresh failed for %s: %s", share_url, gf.get("error"))
            return file_data, False

        gf_files = gf.get("files") or []
        target_fid = str(file_data.get("gofile_file_id") or "")
        match = next((x for x in gf_files if str(x.get("id") or "") == target_fid), None) or (gf_files[0] if gf_files else None)
        if not match or not match.get("direct_url"):
            return file_data, False

        new_url = str(match["direct_url"])
        new_hdrs = dict(gf.get("headers") or {})
        now_dt = datetime.now(timezone.utc)
        updated = dict(file_data)
        updated["external_url"] = new_url
        updated["external_headers"] = new_hdrs
        updated["gofile_refreshed_at"] = now_dt
        if match.get("size"):
            updated["file_size"] = int(match["size"])
        if match.get("name"):
            updated["filename"] = str(match["name"])

        if files_col is not None and short_code:
            try:
                await files_col.update_one(
                    {"short_code": short_code},
                    {
                        "$set": {
                            "external_url": new_url,
                            "external_headers": new_hdrs,
                            "gofile_refreshed_at": now_dt,
                            **({"file_size": int(match["size"])} if match.get("size") else {}),
                        }
                    },
                )
            except Exception as exc:
                logger.warning("gofile: failed saving refreshed URL for %s: %s", short_code, exc)
        logger.info("gofile: refreshed expired link for %s (%s)", short_code or share_url, match.get("name") or "")
        return updated, True



async def get_gofile_download_headers(db=None, *, force_new_guest: bool = False) -> dict[str, str]:
    """Return Cookie + UA headers for direct *.gofile.io/download/... URLs."""
    ua = _get_ua()
    hdrs: dict[str, str] = {"User-Agent": ua}
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
            tok = await _get_account_token(client, db=db, force_new_guest=force_new_guest)
            if tok:
                hdrs["Cookie"] = f"accountToken={tok}"
    except Exception:
        pass
    return hdrs


def register_gofile_command(bot, *, db, is_admin_user) -> None:
    """Register admin-only `/gofile [api_token|clear]` command on the Pyrogram bot."""
    from pyrogram import filters
    from pyrogram.enums import ParseMode

    @bot.on_message(filters.command("gofile") & filters.private)
    async def cmd_gofile(client, message):
        user = message.from_user
        if not user or not is_admin_user(user.id):
            return await message.reply("⛔ Admin only command.")

        parts = (message.text or "").split(maxsplit=1)
        arg = parts[1].strip() if len(parts) > 1 else ""

        if not arg:
            saved = await load_saved_gofile_token(db, force=True)
            env_tok = (os.environ.get("GOFILE_API_TOKEN") or "").strip()
            if saved:
                mode = f"Custom Token (DB): <code>{html.escape(mask_token(saved))}</code>"
            elif env_tok:
                mode = f"Custom Token (ENV): <code>{html.escape(mask_token(env_tok))}</code>"
            else:
                mode = "Auto Guest Account Token (no custom token set)"
            return await message.reply(
                "<b>🔑 GoFile API Token Settings</b>\n\n"
                f"• <b>Current Mode:</b> {mode}\n"
                "• <b>Auto-Refresh:</b> Enabled (expired GoFile watch/download links refresh instantly)\n"
                "• <b>Website Token:</b> Dynamic SHA-256 + backoff retry\n\n"
                "<b>Commands:</b>\n"
                "• <code>/gofile &lt;your_api_token&gt;</code> — Save your GoFile API token (bypasses guest rate limits)\n"
                "• <code>/gofile clear</code> — Remove saved token and use guest tokens",
                parse_mode=ParseMode.HTML,
            )

        if arg.lower() in ("clear", "reset", "off", "remove", "delete"):
            await db.site_settings.update_one(
                {"_id": "gofile"},
                {"$unset": {"api_token": ""}, "$set": {"updated_by": user.id, "updated_at": datetime.now(timezone.utc)}},
                upsert=True,
            )
            set_runtime_gofile_token(None)
            return await message.reply(
                "✅ <b>GoFile API token cleared.</b>\nNow using automatic guest account tokens (or <code>GOFILE_API_TOKEN</code> env if set).",
                parse_mode=ParseMode.HTML,
            )

        token = arg.split()[0].strip()
        if len(token) < 8:
            return await message.reply("❌ That doesn't look like a valid GoFile API token (too short).")

        await db.site_settings.update_one(
            {"_id": "gofile"},
            {
                "$set": {
                    "api_token": token,
                    "updated_by": user.id,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
        set_runtime_gofile_token(token)
        try:
            await message.delete()
        except Exception:
            pass
        return await client.send_message(
            message.chat.id,
            f"✅ <b>GoFile API token saved!</b>\n"
            f"• <b>Token:</b> <code>{html.escape(mask_token(token))}</code>\n"
            f"• All new GoFile extractions and instant watch/download refreshes will use this token immediately.",
            parse_mode=ParseMode.HTML,
        )
