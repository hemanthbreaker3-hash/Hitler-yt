"""Telegram Native Colored Inline Button Builder (Bot API 9.4+).

Reference: https://core.telegram.org/bots/api#inlinekeyboardbutton
Supported native Telegram `style` values:
  - "primary" (blue)
  - "success" (green)
  - "danger"  (red)
"""
from __future__ import annotations

import html
import inspect
import re
from typing import Any

import httpx
from cbgram.types import InlineKeyboardButton as _CbInlineKeyboardButton, InlineKeyboardMarkup

try:
    _IKB_PARAMS = inspect.signature(_CbInlineKeyboardButton.__init__).parameters
    IKB_SUPPORTS_STYLE = "style" in _IKB_PARAMS
except Exception:
    IKB_SUPPORTS_STYLE = False

COLOR_TO_TG_STYLE: dict[str, str] = {
    "blue": "primary",
    "primary": "primary",
    "green": "success",
    "success": "success",
    "red": "danger",
    "danger": "danger",
}


def normalize_btn_style(val: str | None) -> str | None:
    if not val:
        return None
    return COLOR_TO_TG_STYLE.get(str(val).strip().lower())


def infer_button_style(
    text: str,
    callback_data: str | None = None,
    url: str | None = None,
) -> str:
    """Infer a native Telegram button style (primary/success/danger) — always returns a style."""
    t = (text or "").lower()
    c = (callback_data or "").lower()
    if any(
        k in t
        for k in (
            "delete",
            "remove",
            "cancel",
            "close",
            "disable",
            "ban",
            "clear",
            "trash",
            "pause",
            "stop",
            "all off",
            "🔴",
            "🗑",
            "❌",
            "✖",
            "⏸",
        )
    ) or any(k in c for k in ("del", "delete", "remove", "cancel", "clear", "close")):
        return "danger"
    if any(
        k in t
        for k in (
            "add",
            "save",
            "enable",
            "download",
            "done",
            "confirm",
            "refresh",
            "post to",
            "bold: on",
            "all on",
            "retry",
            "resume",
            "yes,",
            "🟢",
            "✅",
            "➕",
            "⚡",
            "📥",
            "⬇",
            "🔄",
        )
    ) or any(k in c for k in ("confirm", "add", "save", "enable", "refresh")):
        return "success"
    return "primary"


def build_button(
    text: str,
    *,
    style: str | None = None,
    url: str | None = None,
    callback_data: str | None = None,
    web_app: Any = None,
    **kwargs: Any,
) -> _CbInlineKeyboardButton:
    """Create a cbgram InlineKeyboardButton with native Telegram color metadata."""
    norm_style = normalize_btn_style(style) or infer_button_style(text, callback_data=callback_data, url=url)
    btn_kwargs: dict[str, Any] = dict(kwargs)
    if url is not None:
        btn_kwargs["url"] = url
    if callback_data is not None:
        btn_kwargs["callback_data"] = callback_data
    if web_app is not None:
        btn_kwargs["web_app"] = web_app

    if IKB_SUPPORTS_STYLE and norm_style:
        try:
            btn = _CbInlineKeyboardButton(text, style=norm_style, **btn_kwargs)
            setattr(btn, "_tg_style", norm_style)
            return btn
        except Exception:
            pass

    btn = _CbInlineKeyboardButton(text, **btn_kwargs)
    if norm_style:
        setattr(btn, "_tg_style", norm_style)
    return btn


def build_markup(rows: list[list[Any]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def _is_inline_markup(reply_markup: Any) -> bool:
    if reply_markup is None or isinstance(reply_markup, type):
        return False
    if hasattr(reply_markup, "inline_keyboard"):
        return True
    return isinstance(reply_markup, (InlineKeyboardMarkup, list, tuple))


def serialize_inline_keyboard(rows: list[list[Any]] | InlineKeyboardMarkup | None) -> list[list[dict[str, Any]]]:
    """Convert button dicts or InlineKeyboardButton rows into Telegram Bot API JSON with styles."""
    if rows is None or isinstance(rows, type):
        return []
    raw_rows = getattr(rows, "inline_keyboard", rows)
    if raw_rows is None or isinstance(raw_rows, type) or not isinstance(raw_rows, (list, tuple)):
        return []
    out: list[list[dict[str, Any]]] = []
    for row in raw_rows:
        r_out: list[dict[str, Any]] = []
        for b in row:
            if isinstance(b, dict):
                item: dict[str, Any] = {"text": str(b.get("text") or "Open")}
                if b.get("url"):
                    item["url"] = str(b["url"])
                elif b.get("callback_data"):
                    item["callback_data"] = str(b["callback_data"])
                elif b.get("web_app"):
                    wa = b["web_app"]
                    wa_url = wa.get("url") if isinstance(wa, dict) else getattr(wa, "url", None)
                    if wa_url:
                        item["web_app"] = {"url": str(wa_url)}
                st = normalize_btn_style(b.get("style")) or infer_button_style(
                    item["text"], callback_data=item.get("callback_data"), url=item.get("url")
                )
                if st:
                    item["style"] = st
                r_out.append(item)
            else:
                text_val = str(getattr(b, "text", "") or "Open")
                item = {"text": text_val}
                url_val = getattr(b, "url", None)
                cb_val = getattr(b, "callback_data", None)
                wa_val = getattr(b, "web_app", None)
                if url_val:
                    item["url"] = str(url_val)
                elif cb_val:
                    item["callback_data"] = str(cb_val)
                elif wa_val and getattr(wa_val, "url", None):
                    item["web_app"] = {"url": str(wa_val.url)}
                st = normalize_btn_style(
                    getattr(b, "_tg_style", None) or getattr(b, "style", None)
                ) or infer_button_style(text_val, callback_data=cb_val, url=url_val)
                if st:
                    item["style"] = st
                r_out.append(item)
        if r_out:
            out.append(r_out)
    return out


def parse_button_lines(raw_text: str) -> tuple[list[list[dict[str, Any]]], str | None]:
    """Parse lines with optional {blue}/{green}/{red}/{primary}/{success}/{danger} anywhere on the line.

    Supported formats:
      B1{blue}: BUTTON NAME : https://example.com -r1
      B1: {green} BUTTON NAME : https://example.com
      {red} BUTTON NAME : https://example.com -r2
      BUTTON NAME {blue} : https://example.com
      BUTTON NAME : https://example.com
    """
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if not lines:
        return [], "No button lines found."

    row_buckets: dict[int, list[dict[str, Any]]] = {}
    auto_row = 1000
    prefix_re = re.compile(r"^(?:B\d+\s*)?(?:\{\s*([a-zA-Z]+)\s*\}\s*)?:\s*(.+)$", re.I)
    any_color_tag_re = re.compile(r"\{\s*([a-zA-Z]+)\s*\}")
    row_flag_re = re.compile(r"(?:^|\s)-r\s*(\d+)\s*$", re.I)
    url_split_re = re.compile(r"\s*:\s*(?=(?:https?|tg)://)", re.I)

    for idx, orig_ln in enumerate(lines, start=1):
        ln = orig_ln
        row_num = None
        m_row = row_flag_re.search(ln)
        if m_row:
            row_num = int(m_row.group(1))
            ln = ln[:m_row.start()].strip()

        style = None
        rest = ln
        m_prefix = prefix_re.match(ln)
        if m_prefix:
            color_raw = (m_prefix.group(1) or "").strip().lower()
            if color_raw:
                style = normalize_btn_style(color_raw)
                if not style:
                    return [], (
                        f"Line {idx}: unsupported color <code>{{{html.escape(color_raw)}}}</code>. "
                        "Use <code>{blue}</code>, <code>{green}</code>, or <code>{red}</code>."
                    )
            rest = m_prefix.group(2).strip()

        parts = url_split_re.split(rest, maxsplit=1)
        if len(parts) != 2:
            return [], f"Line {idx}: invalid format. Use:\n<code>B{idx}{{blue}}: BUTTON NAME : https://example.com</code>"
        btn_name = parts[0].strip()
        btn_url = parts[1].strip()

        # Also support {color} placed anywhere in the button name or after the URL
        if not style:
            m_tag = any_color_tag_re.search(btn_name) or any_color_tag_re.search(btn_url)
            if m_tag:
                color_raw = m_tag.group(1).strip().lower()
                style = normalize_btn_style(color_raw)
                if not style:
                    return [], (
                        f"Line {idx}: unsupported color <code>{{{html.escape(color_raw)}}}</code>. "
                        "Use <code>{blue}</code>, <code>{green}</code>, or <code>{red}</code>."
                    )
        btn_name = re.sub(r"\s+", " ", any_color_tag_re.sub(" ", btn_name)).strip()
        btn_url = any_color_tag_re.sub("", btn_url).strip()

        if not btn_name:
            return [], f"Line {idx}: button name cannot be empty."
        if not re.match(r"^(?:https?|tg)://\S+$", btn_url, re.I):
            return [], f"Line {idx}: invalid URL <code>{html.escape(btn_url)}</code>."

        if not style:
            style = infer_button_style(btn_name, url=btn_url)

        target_row = row_num if row_num is not None else (auto_row := auto_row + 1)
        row_buckets.setdefault(target_row, []).append({
            "text": btn_name,
            "url": btn_url,
            "style": style,
        })

    return [row_buckets[k] for k in sorted(row_buckets.keys())], None


async def send_colored_message(
    bot_token: str,
    chat_id: int | str,
    *,
    text: str = "",
    media_type: str | None = None,
    file_id: str | None = None,
    button_rows: list[list[Any]] | InlineKeyboardMarkup | None = None,
    parse_mode: str = "HTML",
    edit_message_id: int | None = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Send or edit a message/media via Telegram Bot API with native colored buttons."""
    if not bot_token:
        return False, None, "Bot token missing."
    inline_kb = serialize_inline_keyboard(button_rows)

    payload: dict[str, Any] = {"chat_id": chat_id}
    if inline_kb:
        payload["reply_markup"] = {"inline_keyboard": inline_kb}

    mtype = (media_type or "").lower()
    if edit_message_id is not None:
        method = "editMessageText"
        payload["message_id"] = int(edit_message_id)
        payload["text"] = text or "\u200b"
        payload["parse_mode"] = parse_mode
    elif mtype == "photo" and file_id:
        method = "sendPhoto"
        payload["photo"] = file_id
        if text:
            payload["caption"] = (text[:1020] + "...") if len(text) > 1024 else text
            payload["parse_mode"] = parse_mode
    elif mtype == "video" and file_id:
        method = "sendVideo"
        payload["video"] = file_id
        if text:
            payload["caption"] = (text[:1020] + "...") if len(text) > 1024 else text
            payload["parse_mode"] = parse_mode
    elif mtype == "document" and file_id:
        method = "sendDocument"
        payload["document"] = file_id
        if text:
            payload["caption"] = (text[:1020] + "...") if len(text) > 1024 else text
            payload["parse_mode"] = parse_mode
    elif mtype == "animation" and file_id:
        method = "sendAnimation"
        payload["animation"] = file_id
        if text:
            payload["caption"] = (text[:1020] + "...") if len(text) > 1024 else text
            payload["parse_mode"] = parse_mode
    else:
        method = "sendMessage"
        payload["text"] = text or "\u200b"
        payload["parse_mode"] = parse_mode

    try:
        async with httpx.AsyncClient(timeout=20.0) as hc:
            resp = await hc.post(f"https://api.telegram.org/bot{bot_token}/{method}", json=payload)
            data = resp.json()
        if data.get("ok"):
            return True, data.get("result") or {}, "OK"
        if inline_kb and "style" in str(data.get("description") or "").lower():
            for r in inline_kb:
                for it in r:
                    it.pop("style", None)
            async with httpx.AsyncClient(timeout=20.0) as hc:
                resp2 = await hc.post(f"https://api.telegram.org/bot{bot_token}/{method}", json=payload)
                data2 = resp2.json()
            if data2.get("ok"):
                return True, data2.get("result") or {}, "OK"
        return False, None, str(data.get("description") or f"HTTP {resp.status_code}")
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"


def _pyrogram_md_to_html(text: str) -> str:
    """Convert basic cbgram default markdown (**bold**, `code`) to Telegram HTML safely."""
    escaped = html.escape(text or "")
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped, flags=re.S)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return escaped


def _resolve_bot_api_parse_mode(text: str, parse_mode: Any) -> tuple[str, str]:
    if parse_mode is not None:
        pm = str(getattr(parse_mode, "value", parse_mode)).lower()
        if "html" in pm:
            return text, "HTML"
        if "markdown" in pm:
            return text, "Markdown"
    if "**" in (text or "") or "`" in (text or ""):
        return _pyrogram_md_to_html(text), "HTML"
    return text, ""


class _BotApiChatProxy:
    def __init__(self, chat_id: int | str):
        self.id = chat_id


class _BotApiMsgProxy:
    def __init__(self, client: Any, bot_token: str, result: dict[str, Any], fallback_chat_id: int | str):
        self._client = client
        self._bot_token = bot_token
        self.id = int(result.get("message_id") or 0)
        self.message_id = self.id
        chat_obj = result.get("chat") or {}
        self.chat = _BotApiChatProxy(chat_obj.get("id", fallback_chat_id))
        self.text = result.get("text") or result.get("caption") or ""

    async def edit_text(self, text: str, reply_markup: Any = None, parse_mode: Any = None, disable_web_page_preview: bool | None = None, **kwargs: Any):
        return await self._client.edit_message_text(
            self.chat.id,
            self.id,
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True if disable_web_page_preview is None else disable_web_page_preview,
            **kwargs,
        )

    async def edit_reply_markup(self, reply_markup: Any = None, **kwargs: Any):
        return await self._client.edit_message_reply_markup(self.chat.id, self.id, reply_markup=reply_markup, **kwargs)

    async def delete(self, **kwargs: Any):
        return await self._client.delete_messages(self.chat.id, self.id, **kwargs)

    async def reply(self, text: str, **kwargs: Any):
        return await self._client.send_message(self.chat.id, text, reply_to_message_id=self.id, **kwargs)



_TG_BOT_API_HTTP_CLIENT: httpx.AsyncClient | None = None


def _get_tg_bot_api_client() -> httpx.AsyncClient:
    global _TG_BOT_API_HTTP_CLIENT
    if _TG_BOT_API_HTTP_CLIENT is None or _TG_BOT_API_HTTP_CLIENT.is_closed:
        _TG_BOT_API_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0),
            limits=httpx.Limits(max_connections=128, max_keepalive_connections=64, keepalive_expiry=60.0),
            follow_redirects=True,
        )
    return _TG_BOT_API_HTTP_CLIENT


async def tg_bot_api_call(
    bot_token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    http_method: str = "POST",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Call official Telegram Bot API using a shared keep-alive HTTP pool with short FloodWait retry."""
    tok = str(bot_token or "").strip()
    if not tok:
        return {"ok": False, "description": "Bot token missing"}
    url = f"https://api.telegram.org/bot{tok}/{method}"
    hc = _get_tg_bot_api_client()
    for attempt in range(2):
        try:
            if http_method.upper() == "GET":
                resp = await hc.get(url, params=payload or {}, timeout=timeout)
            else:
                resp = await hc.post(url, json=payload or {}, timeout=timeout)
            data = resp.json()
            if data.get("ok"):
                return data
            if resp.status_code == 429 and attempt == 0:
                retry_after = int((data.get("parameters") or {}).get("retry_after") or 1)
                if 0 < retry_after <= 5:
                    import asyncio as _asyncio
                    await _asyncio.sleep(retry_after)
                    continue
            return data
        except Exception as exc:
            if attempt == 0:
                continue
            return {"ok": False, "description": f"{type(exc).__name__}: {exc}"}
    return {"ok": False, "description": "Telegram Bot API request failed"}


def install_bot_api_colored_buttons(client: Any, bot_token: str) -> None:
    """Route InlineKeyboardMarkup messages through Telegram Bot API so native button colors always render."""
    if not client or not bot_token or getattr(client, "_colored_btn_installed", False):
        return
    client._colored_btn_installed = True
    client._bot_api_token = bot_token

    orig_send_message = client.send_message
    orig_edit_text = client.edit_message_text
    orig_edit_markup = client.edit_message_reply_markup
    orig_copy_message = getattr(client, "copy_message", None)
    orig_delete_messages = getattr(client, "delete_messages", None)

    async def _post_bot_api(method: str, payload: dict[str, Any], inline_kb: list[list[dict[str, Any]]] | None = None) -> dict[str, Any]:
        data = await tg_bot_api_call(bot_token, method, payload, timeout=18.0)
        if not data.get("ok") and inline_kb and "style" in str(data.get("description") or "").lower():
            for r in inline_kb:
                for it in r:
                    it.pop("style", None)
            data = await tg_bot_api_call(bot_token, method, payload, timeout=18.0)
        return data

    async def _colored_send_message(chat_id, text, *args, reply_markup=None, parse_mode=None, disable_web_page_preview=None, reply_to_message_id=None, **kwargs):
        if _is_inline_markup(reply_markup) and not args and not kwargs.get("entities"):
            inline_kb = serialize_inline_keyboard(reply_markup)
            if inline_kb:
                send_txt, pm = _resolve_bot_api_parse_mode(str(text or ""), parse_mode)
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "text": send_txt or "\u200b",
                    "reply_markup": {"inline_keyboard": inline_kb},
                }
                if pm:
                    payload["parse_mode"] = pm
                _no_prev = True if disable_web_page_preview is None else bool(disable_web_page_preview)
                payload["disable_web_page_preview"] = _no_prev
                if _no_prev:
                    payload["link_preview_options"] = {"is_disabled": True}
                if reply_to_message_id is not None:
                    payload["reply_parameters"] = {"message_id": int(reply_to_message_id)}
                try:
                    data = await _post_bot_api("sendMessage", payload, inline_kb)
                    if data.get("ok"):
                        return _BotApiMsgProxy(client, bot_token, data.get("result") or {}, chat_id)
                except Exception:
                    pass
        return await orig_send_message(
            chat_id,
            text,
            *args,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True if disable_web_page_preview is None else disable_web_page_preview,
            reply_to_message_id=reply_to_message_id,
            **kwargs,
        )

    async def _colored_edit_text(chat_id, message_id, text, *args, reply_markup=None, parse_mode=None, disable_web_page_preview=None, **kwargs):
        if _is_inline_markup(reply_markup) and not args and not kwargs.get("entities"):
            inline_kb = serialize_inline_keyboard(reply_markup)
            if inline_kb:
                send_txt, pm = _resolve_bot_api_parse_mode(str(text or ""), parse_mode)
                payload: dict[str, Any] = {
                    "chat_id": chat_id,
                    "message_id": int(message_id),
                    "text": send_txt or "\u200b",
                    "reply_markup": {"inline_keyboard": inline_kb},
                }
                if pm:
                    payload["parse_mode"] = pm
                _no_prev = True if disable_web_page_preview is None else bool(disable_web_page_preview)
                payload["disable_web_page_preview"] = _no_prev
                if _no_prev:
                    payload["link_preview_options"] = {"is_disabled": True}
                try:
                    data = await _post_bot_api("editMessageText", payload, inline_kb)
                    if data.get("ok"):
                        res = data.get("result")
                        if isinstance(res, dict):
                            return _BotApiMsgProxy(client, bot_token, res, chat_id)
                        return True
                    if "message is not modified" in str(data.get("description") or "").lower():
                        return True
                except Exception:
                    pass
        return await orig_edit_text(
            chat_id,
            message_id,
            text,
            *args,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=True if disable_web_page_preview is None else disable_web_page_preview,
            **kwargs,
        )

    async def _colored_edit_markup(chat_id, message_id, reply_markup=None, **kwargs):
        if _is_inline_markup(reply_markup) and not kwargs:
            inline_kb = serialize_inline_keyboard(reply_markup)
            if inline_kb:
                payload = {
                    "chat_id": chat_id,
                    "message_id": int(message_id),
                    "reply_markup": {"inline_keyboard": inline_kb},
                }
                try:
                    data = await _post_bot_api("editMessageReplyMarkup", payload, inline_kb)
                    if data.get("ok") or "message is not modified" in str(data.get("description") or "").lower():
                        return True
                except Exception:
                    pass
        return await orig_edit_markup(chat_id, message_id, reply_markup=reply_markup, **kwargs)

    async def _colored_copy_message(chat_id, from_chat_id, message_id, caption=None, parse_mode=None, reply_markup=None, reply_to_message_id=None, **kwargs):
        if orig_copy_message is None:
            raise RuntimeError("copy_message is not available on this client")
        if not kwargs.get("caption_entities"):
            inline_kb = serialize_inline_keyboard(reply_markup) if _is_inline_markup(reply_markup) else None
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "from_chat_id": from_chat_id,
                "message_id": int(message_id),
            }
            if inline_kb:
                payload["reply_markup"] = {"inline_keyboard": inline_kb}
            if caption is not None:
                cap_txt, pm = _resolve_bot_api_parse_mode(str(caption), parse_mode)
                payload["caption"] = cap_txt
                if pm:
                    payload["parse_mode"] = pm
            if reply_to_message_id is not None:
                payload["reply_parameters"] = {"message_id": int(reply_to_message_id)}
            try:
                data = await _post_bot_api("copyMessage", payload, inline_kb)
                if data.get("ok"):
                    res = data.get("result") or {}
                    mid = res.get("message_id") if isinstance(res, dict) else None
                    return _BotApiMsgProxy(client, bot_token, {"message_id": mid} if mid else {}, chat_id)
            except Exception:
                pass
        return await orig_copy_message(
            chat_id,
            from_chat_id,
            message_id,
            caption=caption,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
            reply_to_message_id=reply_to_message_id,
            **kwargs,
        )

    client.send_message = _colored_send_message
    client.edit_message_text = _colored_edit_text
    client.edit_message_reply_markup = _colored_edit_markup
    if orig_copy_message is not None:
        client.copy_message = _colored_copy_message
    if orig_delete_messages is not None:
        async def _bot_api_delete_messages(chat_id, message_ids, *args, **kwargs):
            mids = [int(m) for m in (message_ids if isinstance(message_ids, (list, tuple, set)) else [message_ids]) if m]
            if mids and not args:
                try:
                    if len(mids) == 1:
                        d = await tg_bot_api_call(bot_token, "deleteMessage", {"chat_id": chat_id, "message_id": mids[0]}, timeout=10.0)
                    else:
                        d = await tg_bot_api_call(bot_token, "deleteMessages", {"chat_id": chat_id, "message_ids": mids[:100]}, timeout=10.0)
                    if d.get("ok"):
                        return True
                except Exception:
                    pass
            return await orig_delete_messages(chat_id, message_ids, *args, **kwargs)
        client.delete_messages = _bot_api_delete_messages
