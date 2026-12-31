"""Auto-Update Channel broadcaster for newly added / updated catalog pages."""
from __future__ import annotations

import asyncio

import datetime
import html
import logging
import re
from typing import Any

from cbgram.enums import ChatMemberStatus, ParseMode
from app.utils.button_build import build_button, build_markup

from app.database.connection import (
    db,
    get_active_cloudflare_url,
    get_watch_page_base_url,
    settings,
)

logger = logging.getLogger(__name__)

_SETTINGS_ID = "autoupdate"
_recent_autoupdate_posts: dict[str, float] = {}
_autoupdate_lock = asyncio.Lock()

_SEASON_EP_PATTERNS = (
    re.compile(r"S0*([0-9]{1,3})[ ._\-]*E(?:p|pisode)?[ ._\-]*0*([0-9]{1,4})", re.I),
    re.compile(r"0*([0-9]{1,3})[ ]*[xX][ ]*0*([0-9]{1,4})"),
    re.compile(r"Season[ ._\-]*0*([0-9]{1,3})[ ._\-]*(?:Episode|Ep|E)[ ._\-]*0*([0-9]{1,4})", re.I),
)
_EP_ONLY_RE = re.compile(r"(?:Episode|Ep)[ ._\-]*0*([0-9]{1,4})", re.I)


def _normalize_image_mode(val: Any) -> str:
    s = str(val or "").strip().lower()
    return "portrait" if s == "portrait" else "landscape"


async def get_autoupdate_config() -> dict[str, Any]:
    doc = await db.site_settings.find_one({"_id": _SETTINGS_ID}) or {}
    channels = doc.get("channels") if isinstance(doc.get("channels"), list) else []
    clean_channels = []
    seen = set()
    for ch in channels:
        if not isinstance(ch, dict) or ch.get("chat_id") is None:
            continue
        cid = int(ch["chat_id"])
        if cid in seen:
            continue
        seen.add(cid)
        clean_channels.append({
            "chat_id": cid,
            "title": str(ch.get("title") or cid),
            "username": ch.get("username") or None,
        })
    return {
        "enabled": bool(doc.get("enabled", False)),
        "channels": clean_channels,
        "series_image_mode": _normalize_image_mode(doc.get("series_image_mode")),
        "movie_image_mode": _normalize_image_mode(doc.get("movie_image_mode")),
    }


async def save_autoupdate_config(
    enabled: bool,
    channels: list[dict],
    series_image_mode: str | None = None,
    movie_image_mode: str | None = None,
) -> None:
    patch: dict[str, Any] = {
        "enabled": bool(enabled),
        "channels": channels,
        "updated_at": datetime.datetime.now(datetime.timezone.utc),
    }
    if series_image_mode is not None:
        patch["series_image_mode"] = _normalize_image_mode(series_image_mode)
    if movie_image_mode is not None:
        patch["movie_image_mode"] = _normalize_image_mode(movie_image_mode)
    await db.site_settings.update_one(
        {"_id": _SETTINGS_ID},
        {"$set": patch},
        upsert=True,
    )



async def _verify_channel_via_bot_api(bot_token: str, chat_ref) -> tuple[bool, dict | None, str]:
    import httpx
    if not bot_token:
        return False, None, "Bot token missing."
    try:
        async with httpx.AsyncClient(timeout=15.0) as hc:
            r_chat = await hc.get(f"https://api.telegram.org/bot{bot_token}/getChat", params={"chat_id": chat_ref})
            d_chat = r_chat.json()
            if not d_chat.get("ok"):
                return False, None, str(d_chat.get("description") or "Cannot access channel via Bot API.")
            chat = d_chat["result"]
            cid = int(chat["id"])
            r_me = await hc.get(f"https://api.telegram.org/bot{bot_token}/getMe")
            d_me = r_me.json()
            if not d_me.get("ok"):
                return False, None, "Cannot resolve bot user via Bot API."
            me_id = int(d_me["result"]["id"])
            r_mem = await hc.get(f"https://api.telegram.org/bot{bot_token}/getChatMember", params={"chat_id": cid, "user_id": me_id})
            d_mem = r_mem.json()
            if not d_mem.get("ok"):
                return False, None, str(d_mem.get("description") or "Bot is not a member of that channel.")
            mem = d_mem["result"]
            status = str(mem.get("status") or "").lower()
            ctype = str(chat.get("type") or "").lower()
            if ctype == "channel":
                if status not in ("administrator", "creator"):
                    return False, None, "Bot must be an Administrator in the channel with Post Messages permission."
                if mem.get("can_post_messages") is False:
                    return False, None, "Bot lacks Post Messages permission in that channel."
            else:
                if status not in ("member", "administrator", "creator"):
                    return False, None, "Bot must be a member/admin with permission to send messages."
            info = {
                "chat_id": cid,
                "title": str(chat.get("title") or chat.get("username") or cid),
                "username": chat.get("username") or None,
            }
            return True, info, "OK"
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"

async def verify_channel_post_permission(client, chat_ref) -> tuple[bool, dict | None, str]:
    """Verify the bot is in the channel/group and has permission to post messages."""
    try:
        chat = await client.get_chat(chat_ref)
    except Exception as exc:
        ok_api, info_api, err_api = await _verify_channel_via_bot_api(settings.BOT_TOKEN, chat_ref)
        if ok_api:
            return True, info_api, "OK"
        return False, None, f"Cannot access chat `{chat_ref}`: {err_api}"

    chat_id = getattr(chat, "id", None)
    if not chat_id:
        return False, None, "Could not resolve chat ID."

    try:
        me = await client.get_me()
        member = await client.get_chat_member(chat_id, me.id)
    except Exception as exc:
        ok_api, info_api, err_api = await _verify_channel_via_bot_api(settings.BOT_TOKEN, chat_id)
        if ok_api:
            return True, info_api, "OK"
        return False, None, f"Bot is not in `{getattr(chat, 'title', chat_id)}` or cannot verify permissions ({err_api})."

    status = getattr(member, "status", None)
    chat_type = str(getattr(getattr(chat, "type", ""), "value", getattr(chat, "type", ""))).lower()

    if "channel" in chat_type:
        if status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return False, None, "Bot must be an **Administrator** in the channel with **Post Messages** permission."
        priv = getattr(member, "privileges", None)
        can_post = getattr(priv, "can_post_messages", None) if priv is not None else getattr(member, "can_post_messages", None)
        if can_post is False:
            return False, None, "Bot lacks **Post Messages** permission in that channel."
    else:
        if status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
            return False, None, "Bot must be a member/admin with permission to send messages."
        priv = getattr(member, "privileges", None)
        can_send = getattr(priv, "can_send_messages", None) if priv is not None else getattr(member, "can_send_messages", None)
        if can_send is False:
            return False, None, "Bot does not have permission to send messages in that chat."

    info = {
        "chat_id": int(chat_id),
        "title": str(getattr(chat, "title", None) or getattr(chat, "username", None) or chat_id),
        "username": getattr(chat, "username", None) or None,
    }
    return True, info, "OK"


def _parse_seasons_and_episodes(groups: list[dict]) -> tuple[dict[int, int], int]:
    season_counts: dict[int, int] = {}
    unnumbered = 0
    for g in groups:
        if not isinstance(g, dict):
            continue
        name = str(g.get("name") or "").strip()
        matched = False
        for pat in _SEASON_EP_PATTERNS:
            m = pat.search(name)
            if m:
                s_num = int(m.group(1))
                if s_num > 0:
                    season_counts[s_num] = season_counts.get(s_num, 0) + 1
                    matched = True
                    break
        if not matched:
            m_ep = _EP_ONLY_RE.search(name)
            if m_ep:
                season_counts[1] = season_counts.get(1, 0) + 1
            else:
                unnumbered += 1
    return season_counts, unnumbered


def _extract_genres(page_doc: dict) -> str:
    raw = page_doc.get("genres")
    items: list[str] = []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, list):
        for g in raw:
            if isinstance(g, dict):
                n = str(g.get("name") or "").strip()
                if n:
                    items.append(n)
            elif g is not None:
                n = str(g).strip()
                if n:
                    items.append(n)
    if not items and page_doc.get("genre"):
        items = [x.strip() for x in str(page_doc["genre"]).split(",") if x.strip()]
    deduped = []
    seen = set()
    for it in items:
        k = it.lower()
        if k not in seen:
            seen.add(k)
            deduped.append(it)
    return ", ".join(deduped) if deduped else "Anime / Action"



_LANG_CODE_MAP = {
    "te": "TEL", "tel": "TEL", "telugu": "TEL",
    "ta": "TAM", "tam": "TAM", "tamil": "TAM",
    "hi": "HIN", "hin": "HIN", "hindi": "HIN",
    "en": "ENG", "eng": "ENG", "english": "ENG",
    "ml": "MAL", "mal": "MAL", "malayalam": "MAL",
    "kn": "KAN", "kan": "KAN", "kannada": "KAN",
    "ja": "JPN", "jpn": "JPN", "jap": "JPN", "japanese": "JPN",
    "ko": "KOR", "kor": "KOR", "korean": "KOR",
    "zh": "CHI", "chi": "CHI", "zho": "CHI", "chinese": "CHI",
    "es": "SPA", "spa": "SPA", "spanish": "SPA",
    "fr": "FRE", "fre": "FRE", "fra": "FRE", "french": "FRE",
    "de": "GER", "ger": "GER", "deu": "GER", "german": "GER",
    "bn": "BEN", "ben": "BEN", "bengali": "BEN",
    "mr": "MAR", "mar": "MAR", "marathi": "MAR",
    "pa": "PAN", "pan": "PAN", "punjabi": "PAN",
    "ar": "ARA", "ara": "ARA", "arabic": "ARA",
    "ru": "RUS", "rus": "RUS", "russian": "RUS",
    "it": "ITA", "ita": "ITA", "italian": "ITA",
    "pt": "POR", "por": "POR", "portuguese": "POR",
    "id": "IND", "ind": "IND", "indonesian": "IND",
    "th": "THA", "tha": "THA", "thai": "THA",
    "vi": "VIE", "vie": "VIE", "vietnamese": "VIE",
}
_LANG_TEXT_PAT = re.compile(
    r"\b(telugu|tamil|hindi|english|malayalam|kannada|japanese|korean|chinese|spanish|french|german|bengali|marathi|punjabi|arabic|russian|italian|portuguese|indonesian|thai|vietnamese|tel|tam|hin|eng|mal|kan|jpn|kor)\b",
    re.I,
)


def _norm_lang_code(val: str | None) -> str | None:
    if not val:
        return None
    s = re.sub(r"[^a-zA-Z]", "", str(val).strip()).lower()
    if not s or s in ("und", "unknown", "none", "na", "audio", "dual", "triple", "multi"):
        return None
    if s in _LANG_CODE_MAP:
        return _LANG_CODE_MAP[s]
    if 2 <= len(s) <= 3:
        return s.upper()
    return s[:3].upper()


def _format_audio_label(codes: list[str], track_count: int = 0) -> str:
    clean = []
    seen = set()
    for c in codes:
        nc = _norm_lang_code(c)
        if nc and nc not in seen:
            seen.add(nc)
            clean.append(nc)
    n = max(len(clean), track_count if len(clean) == 0 else len(clean))
    joined = " + ".join(clean)
    if len(clean) == 1 and track_count <= 1:
        return clean[0]
    if n == 2:
        return f"Dual Audio ({joined})" if clean else "Dual Audio"
    if n == 3:
        return f"Triple Audio ({joined})" if clean else "Triple Audio"
    if n >= 4:
        return f"Multi Audio ({joined})" if clean else "Multi Audio"
    return joined if clean else "Multi Audio"


async def _detect_audio_languages(page_doc: dict, client=None) -> str:
    """Detect audio tracks from first/majority groups (watch/files_col/ffprobe) and format Dual/Triple/Multi Audio."""
    from collections import Counter
    from app.database.connection import files_col
    from app.utils.helpers import extract_short_code_from_media_url

    manual_raw = page_doc.get("languages")
    manual_codes: list[str] = []
    if isinstance(manual_raw, str):
        manual_codes = [x.strip() for x in manual_raw.split(",") if x.strip()]
    elif isinstance(manual_raw, list):
        manual_codes = [str(x).strip() for x in manual_raw if str(x).strip()]

    all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    watch_groups = [g for g in all_groups if str(g.get("box") or "watch").strip().lower() in ("watch", "")]
    ordered_groups = list(reversed(watch_groups)) + list(reversed([g for g in all_groups if g not in watch_groups]))

    first_group_codes: list[str] = []
    group_code_lists: list[list[str]] = []
    max_track_count = 0

    for g in ordered_groups[:8]:
        g_codes: list[str] = []
        g_tracks_count = 0
        for b in (g.get("buttons") or [])[:2]:
            if not isinstance(b, dict):
                continue
            raw_u = str(b.get("url") or "").strip()
            sc = extract_short_code_from_media_url(raw_u)
            if not sc and "start=file_" in raw_u:
                m_st = re.search(r"start=file_([A-Za-z0-9_-]{3,64})", raw_u)
                if m_st:
                    sc = m_st.group(1)
            if not sc:
                continue
            try:
                fdoc = await files_col.find_one({"short_code": sc})
                if not fdoc:
                    continue
                tinfo = fdoc.get("tracks_info")
                if (not tinfo or tinfo.get("error")) and client is not None:
                    try:
                        from app.streamer.probe import probe_tracks
                        cid = fdoc.get("chat_id") or fdoc.get("storage_chat_id")
                        mid = fdoc.get("message_id") or fdoc.get("storage_message_id")
                        if cid and mid:
                            msg = await client.get_messages(cid, mid)
                            if isinstance(msg, list):
                                msg = msg[0] if msg else None
                            if msg and not getattr(msg, "empty", False):
                                tinfo = await probe_tracks(client, msg, int(fdoc.get("file_size") or 0))
                                if tinfo and not tinfo.get("error"):
                                    await files_col.update_one({"short_code": sc}, {"$set": {"tracks_info": tinfo}})
                    except Exception:
                        pass
                atracks = (tinfo or {}).get("audio_tracks") or []
                if isinstance(atracks, list) and len(atracks) > g_tracks_count:
                    g_tracks_count = len(atracks)
                for tr in atracks:
                    if not isinstance(tr, dict):
                        continue
                    for cand in (tr.get("language"), tr.get("title")):
                        nc = _norm_lang_code(cand)
                        if nc and nc not in g_codes:
                            g_codes.append(nc)
                            break
                fname = str(fdoc.get("filename") or "")
                for m in _LANG_TEXT_PAT.findall(fname):
                    nc = _norm_lang_code(m)
                    if nc and nc not in g_codes:
                        g_codes.append(nc)
                if g_codes:
                    break
            except Exception:
                pass

        if not g_codes:
            for m in _LANG_TEXT_PAT.findall(str(g.get("name") or "")):
                nc = _norm_lang_code(m)
                if nc and nc not in g_codes:
                    g_codes.append(nc)

        if g_tracks_count > max_track_count:
            max_track_count = g_tracks_count
        if g_codes:
            if not first_group_codes:
                first_group_codes = g_codes
            group_code_lists.append(g_codes)

    detected_codes: list[str] = []
    if group_code_lists:
        sig_counts = Counter(tuple(sorted(c)) for c in group_code_lists)
        top_sig, top_cnt = sig_counts.most_common(1)[0]
        if top_cnt >= 2 and top_cnt >= (len(group_code_lists) / 2):
            for gl in group_code_lists:
                if tuple(sorted(gl)) == top_sig:
                    detected_codes = gl
                    break
        if not detected_codes:
            detected_codes = first_group_codes

    final_codes = detected_codes or manual_codes
    if not manual_codes and detected_codes and page_doc.get("slug"):
        try:
            await db.catalog_pages.update_one(
                {"slug": page_doc["slug"]},
                {"$set": {"languages": detected_codes}},
            )
            page_doc["languages"] = detected_codes
        except Exception:
            pass

    return _format_audio_label(final_codes, track_count=max_track_count)

def _extract_languages(page_doc: dict, detected_label: str | None = None) -> str:
    raw = page_doc.get("languages")
    items: list[str] = []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    if detected_label:
        return detected_label
    if items:
        return _format_audio_label(items)
    return "Multi Audio"


def _sort_quality_list(quals: list[str]) -> list[str]:
    def _qkey(q: str) -> tuple[int, str]:
        s = q.lower()
        if "360" in s: return (1, s)
        if "480" in s: return (2, s)
        if "720" in s: return (3, s)
        if "1080" in s: return (4, s)
        if "1440" in s or "2k" in s: return (5, s)
        if "2160" in s or "4k" in s: return (6, s)
        return (9, s)
    return sorted(quals, key=_qkey)

def _extract_qualities(groups: list[dict]) -> str:
    quals: list[str] = []
    seen = set()
    for g in groups:
        if not isinstance(g, dict):
            continue
        for b in (g.get("buttons") or []):
            if not isinstance(b, dict):
                continue
            q = str(b.get("name") or b.get("text") or "").strip()
            if not q:
                continue
            k = q.lower()
            if k not in seen:
                seen.add(k)
                quals.append(q)
    return ", ".join(_sort_quality_list(quals)) if quals else "HD"


def _is_movie_doc(page_doc: dict, seasons_sorted: list[int]) -> bool:
    mt = str(page_doc.get("media_type") or "").strip().lower()
    if mt == "movie":
        return True
    if mt in ("tv", "series", "anime"):
        return False
    cats = " ".join(str(x).lower() for x in (page_doc.get("categories") or [page_doc.get("category") or ""]))
    if any(k in cats for k in ("series", "tv", "kdrama", "cdrama", "web-series")):
        return False
    return len(seasons_sorted) == 0


def _fmt_size_mb(size_bytes: int) -> str:
    if size_bytes <= 0:
        return ""
    mb = size_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.0f} MB"


async def _collect_post_extras(page_doc: dict, target_groups: list[dict]) -> dict[str, str]:
    from app.database.connection import files_col
    from app.utils.helpers import extract_short_code_from_media_url

    sub_langs: list[str] = []
    size_parts: list[str] = []
    seen_q: set[str] = set()

    for g in target_groups[:2]:
        if not isinstance(g, dict):
            continue
        for b in (g.get("buttons") or [])[:5]:
            if not isinstance(b, dict):
                continue
            qname = str(b.get("name") or b.get("text") or "").strip()
            raw_u = str(b.get("url") or "").strip()
            sc = extract_short_code_from_media_url(raw_u)
            if not sc and "start=file_" in raw_u:
                m_st = re.search(r"start=file_([A-Za-z0-9_-]{3,64})", raw_u)
                if m_st:
                    sc = m_st.group(1)
            if not sc:
                continue
            try:
                fdoc = await files_col.find_one({"short_code": sc}, {"file_size": 1, "tracks_info": 1})
                if not fdoc:
                    continue
                fsize = int(fdoc.get("file_size") or 0)
                if fsize > 0 and qname and qname.lower() not in seen_q:
                    seen_q.add(qname.lower())
                    size_parts.append(f"{qname} ({_fmt_size_mb(fsize)})")
                tinfo = fdoc.get("tracks_info") or {}
                for st in (tinfo.get("subtitle_tracks") or []):
                    if isinstance(st, dict):
                        nc = _norm_lang_code(st.get("language") or st.get("title"))
                        if nc and nc not in sub_langs:
                            sub_langs.append(nc)
            except Exception:
                pass

    return {
        "sizes_line": " • ".join(size_parts[:4]),
        "subs_line": ("ESub (" + ", ".join(sub_langs[:4]) + ")") if sub_langs else "",
    }


def _safe_caption_fit(body: str, plot_block: str = "", size_row: str = "", sub_row: str = "", limit: int = 990) -> str:
    """Ensure Telegram photo captions stay safely under the 1024-char HTML limit without breaking tags."""
    out = body
    if len(out) > limit and plot_block and plot_block in out:
        out = out.replace(plot_block, "", 1)
    if len(out) > limit and size_row and size_row in out:
        out = out.replace(size_row, "", 1)
    if len(out) > limit and sub_row and sub_row in out:
        out = out.replace(sub_row, "", 1)
    return out


def format_autoupdate_post(
    page_doc: dict,
    base_url: str,
    detected_audio_label: str | None = None,
    extras: dict[str, str] | None = None,
) -> str:
    title = str(page_doc.get("title") or page_doc.get("name") or page_doc.get("slug") or "Untitled").strip()
    slug = str(page_doc.get("slug") or "").strip()
    raw_date = str(page_doc.get("release_date") or page_doc.get("first_air_date") or page_doc.get("year") or "").strip()
    today_year = datetime.datetime.now().year
    start_year = raw_date[:4] if len(raw_date) >= 4 and raw_date[:4].isdigit() else str(today_year)

    all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    watch_groups = [g for g in all_groups if str(g.get("box") or "watch").strip().lower() in ("watch", "")]
    target_groups = watch_groups or all_groups

    season_counts, _ = _parse_seasons_and_episodes(target_groups)
    seasons_sorted = sorted(season_counts.keys())
    genres_line = _extract_genres(page_doc)
    langs_line = _extract_languages(page_doc, detected_audio_label)
    qualities_raw = _extract_qualities(target_groups)
    qual_badges = " • ".join(f"<code>{html.escape(q.strip())}</code>" for q in qualities_raw.split(",") if q.strip()) or "<code>HD</code>"
    page_url = f"{base_url.rstrip('/')}/title/{slug}" if slug else base_url.rstrip("/")
    brand_name = html.escape(str(getattr(settings, "BRANDING", "OTT") or "OTT").strip().upper())

    extras = extras or {}
    sizes_line = (extras.get("sizes_line") or "").strip()
    subs_line = (extras.get("subs_line") or "").strip()

    rating_val = page_doc.get("rating")
    rating_badge = ""
    try:
        if rating_val is not None and float(rating_val) > 0:
            rating_badge = f"  •  ⭐ <code>{float(rating_val):.1f}/10</code>"
    except Exception:
        pass

    raw_plot = re.sub(r"\s+", " ", str(page_doc.get("overview") or page_doc.get("description") or "").strip())
    if len(raw_plot) > 200:
        raw_plot = raw_plot[:196].rsplit(" ", 1)[0].rstrip(".,;:") + "…"
    plot_block = (
        f"\n<blockquote expandable>📝 <b>Synopsis</b>\n<i>{html.escape(raw_plot)}</i></blockquote>"
        if raw_plot
        else ""
    )

    sub_row = f"\n💬 <b>Subtitles:</b> {html.escape(subs_line)}" if subs_line else ""
    size_row = f"\n📦 <b>Size:</b> <code>{html.escape(sizes_line)}</code>" if sizes_line else ""

    if _is_movie_doc(page_doc, seasons_sorted):
        body = (
            f"🎬 <b>{html.escape(title.upper())} ({html.escape(start_year)})</b>\n"
            f"<i>⚡ {brand_name} • Movie Release</i>\n"
            f"<blockquote>"
            f"🍿 <b>Title:</b> {html.escape(title)}\n"
            f"📅 <b>Year:</b> <code>{html.escape(start_year)}</code>{rating_badge}\n"
            f"🎭 <b>Genres:</b> {html.escape(genres_line)}\n"
            f"🔊 <b>Audio:</b> <b>{html.escape(langs_line)}</b>"
            f"{sub_row}\n"
            f"🎞️ <b>Quality:</b> {qual_badges}"
            f"{size_row}"
            f"</blockquote>"
            f"{plot_block}\n\n"
            f"🚀 <b>Watch &amp; Download:</b> "
            f"<a href=\"{html.escape(page_url, quote=True)}\"><b>Open {brand_name}</b></a>"
        )
        return _safe_caption_fit(body, plot_block=plot_block, size_row=size_row, sub_row=sub_row)

    header_year = f"{start_year}-{str(today_year)[-2:]}" if (len(seasons_sorted) > 1 and start_year != str(today_year)) else start_year
    year_line = f"{start_year} - {today_year}" if (len(seasons_sorted) > 1 and start_year != str(today_year)) else start_year

    if len(seasons_sorted) == 1:
        season_line = f"Season {seasons_sorted[0]}"
    elif len(seasons_sorted) > 1:
        season_line = "Season " + ", ".join(str(s) for s in seasons_sorted[:-1]) + f" & {seasons_sorted[-1]}"
    else:
        season_line = "Season 1"

    if seasons_sorted:
        total_eps = sum(season_counts.values())
        ep_parts = [f"S{s:02d} ({season_counts[s]} Eps)" for s in seasons_sorted]
        episodes_line = " • ".join(ep_parts) + (f" — {total_eps} Total" if len(seasons_sorted) > 1 else "")
    else:
        episodes_line = f"{max(1, len(target_groups))} Episode(s)"

    body = (
        f"📺 <b>{html.escape(title.upper())} ({html.escape(header_year)})</b>\n"
        f"<i>🔥 {brand_name} • Series Update</i>\n"
        f"<blockquote>"
        f"🎬 <b>Title:</b> {html.escape(title)}\n"
        f"📅 <b>Year:</b> <code>{html.escape(year_line)}</code>{rating_badge}\n"
        f"📂 <b>Seasons:</b> {html.escape(season_line)}\n"
        f"🎞️ <b>Episodes:</b> {html.escape(episodes_line)}\n"
        f"🎭 <b>Genres:</b> {html.escape(genres_line)}\n"
        f"🔊 <b>Audio:</b> <b>{html.escape(langs_line)}</b>"
        f"{sub_row}\n"
        f"⚡ <b>Quality:</b> {qual_badges}"
        f"{size_row}"
        f"</blockquote>"
        f"{plot_block}\n\n"
        f"🚀 <b>Watch &amp; Download:</b> "
        f"<a href=\"{html.escape(page_url, quote=True)}\"><b>Open {brand_name}</b></a>"
    )
    return _safe_caption_fit(body, plot_block=plot_block, size_row=size_row, sub_row=sub_row)


def _build_autoupdate_rich_blocks(
    page_doc: dict,
    base_url: str,
    detected_audio_label: str | None = None,
    extras: dict[str, str] | None = None,
) -> list[dict]:
    """Build Telegram Bot API 10.3+ InputRichBlock list for text-only /autoubdate posts."""
    title = str(page_doc.get("title") or page_doc.get("name") or page_doc.get("slug") or "Untitled").strip()
    slug = str(page_doc.get("slug") or "").strip()
    raw_date = str(page_doc.get("release_date") or page_doc.get("first_air_date") or page_doc.get("year") or "").strip()
    year = raw_date[:4] if len(raw_date) >= 4 and raw_date[:4].isdigit() else str(datetime.datetime.now().year)
    all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    watch_groups = [g for g in all_groups if str(g.get("box") or "watch").strip().lower() in ("watch", "")]
    target_groups = watch_groups or all_groups
    season_counts, _ = _parse_seasons_and_episodes(target_groups)
    seasons_sorted = sorted(season_counts.keys())
    is_movie = _is_movie_doc(page_doc, seasons_sorted)
    genres_line = _extract_genres(page_doc)
    langs_line = _extract_languages(page_doc, detected_audio_label)
    qualities_raw = _extract_qualities(target_groups)
    page_url = f"{base_url.rstrip('/')}/title/{slug}" if slug else base_url.rstrip("/")
    extras = extras or {}
    icon = "🎬" if is_movie else "📺"

    rows = [
        [{"text": "Year"}, {"text": year}],
        [{"text": "Genres"}, {"text": genres_line}],
        [{"text": "Audio"}, {"text": langs_line}],
        [{"text": "Qualities"}, {"text": qualities_raw}],
    ]
    if not is_movie and seasons_sorted:
        ep_summary = " • ".join(f"S{s:02d} ({season_counts[s]} Eps)" for s in seasons_sorted)
        rows.insert(1, [{"text": "Seasons & Eps"}, {"text": ep_summary}])
    if extras.get("subs_line"):
        rows.append([{"text": "Subtitles"}, {"text": extras["subs_line"]}])
    if extras.get("sizes_line"):
        rows.append([{"text": "Size"}, {"text": extras["sizes_line"]}])

    blocks: list[dict] = [
        {"type": "section_heading", "text": f"{icon} {title.upper()} ({year})"},
        {"type": "table", "rows": rows},
    ]
    raw_plot = re.sub(r"\s+", " ", str(page_doc.get("overview") or page_doc.get("description") or "").strip())
    if raw_plot:
        blocks.append({
            "type": "details",
            "summary": "📝 Synopsis",
            "blocks": [{"type": "paragraph", "text": raw_plot[:400]}],
        })
    blocks.append({
        "type": "paragraph",
        "text": f"📥 Watch & Download: {page_url}",
    })
    return blocks

async def broadcast_autoupdate(page_doc: dict | None, client=None, new_groups: list[dict] | None = None, force: bool = False) -> int:
    """Post the formatted update to all configured channels once (deduped for automatic triggers)."""
    try:
        import time
        slug = str((page_doc or {}).get("slug") or "").strip()
        async with _autoupdate_lock:
            if not force and slug:
                now = time.monotonic()
                last = _recent_autoupdate_posts.get(slug, 0.0)
                if now - last < 20.0:
                    return 0
                _recent_autoupdate_posts[slug] = now
                if len(_recent_autoupdate_posts) > 200:
                    for k in [k for k, v in _recent_autoupdate_posts.items() if now - v > 60.0]:
                        _recent_autoupdate_posts.pop(k, None)
            return await _broadcast_autoupdate_inner(page_doc, client=client, new_groups=new_groups, force=force)
    except Exception as top_exc:
        logger.warning("broadcast_autoupdate error: %s", top_exc)
        return 0


async def _build_autoupdate_get_files_url(page_doc: dict, target_groups: list[dict], client=None) -> str | None:
    import hashlib
    from urllib.parse import urlparse, parse_qs, unquote
    from app.database.connection import files_col
    from app.utils.helpers import extract_any_playable_short_code, generate_short_code

    runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
    fs_user = (
        str(runtime.get("filestore_bot_username") or "").strip().lstrip("@")
        or str(getattr(settings, "FILESTORE_BOT_USERNAME", "") or "").strip().lstrip("@")
        or str(getattr(getattr(client, "me", None), "username", "") or "").strip().lstrip("@")
    )
    if not fs_user:
        return None

    codes: list[str] = []
    seen: set[str] = set()
    bundle_groups: list[dict] = []
    for g_idx, g in enumerate(target_groups or [], start=1):
        if not isinstance(g, dict):
            continue
        g_name = str(g.get("name") or f"Group {g_idx}").strip()
        g_btns: list[dict] = []
        for b in (g.get("buttons") or []):
            if not isinstance(b, dict):
                continue
            raw_burl = str(b.get("url") or b.get("link") or "").strip()
            sc = str(b.get("code") or "").strip() or extract_any_playable_short_code(raw_burl)
            if not sc and raw_burl:
                ext_url = ""
                if "/watch/ext" in raw_burl or "/watch?" in raw_burl:
                    try:
                        qs = parse_qs(urlparse(raw_burl).query)
                        cand_u = str((qs.get("url") or [""])[0]).strip()
                        if cand_u.startswith(("http://", "https://")):
                            ext_url = cand_u
                    except Exception:
                        pass
                elif raw_burl.startswith(("http://", "https://")) and not any(d in raw_burl.lower() for d in ("t.me/", "telegram.me/", "telegram.dog/")):
                    ext_url = raw_burl
                if ext_url:
                    sc = "ext_" + hashlib.sha1(ext_url.encode("utf-8")).hexdigest()[:12]
                    try:
                        path_name = unquote(urlparse(ext_url).path.rstrip("/").split("/")[-1]) or "video.mp4"
                        await files_col.update_one(
                            {"short_code": sc},
                            {"$setOnInsert": {
                                "file_id": sc,
                                "file_unique_id": sc,
                                "filename": str(b.get("name") or b.get("text") or path_name).strip() or path_name,
                                "mime_type": "video/mp4",
                                "file_size": 0,
                                "uploader_id": 0,
                                "created_at": datetime.datetime.now(datetime.timezone.utc),
                                "expiry_time": None,
                                "access_count": 0,
                                "short_code": sc,
                                "chat_id": 0,
                                "message_id": 0,
                                "external_url": ext_url,
                            }},
                            upsert=True,
                        )
                    except Exception:
                        pass
            if sc:
                if sc not in seen:
                    seen.add(sc)
                    codes.append(sc)
                g_btns.append({
                    "name": str(b.get("name") or b.get("text") or "Download").strip() or "Download",
                    "code": sc,
                })
        if g_btns:
            bundle_groups.append({"name": g_name, "buttons": g_btns})
    if not codes:
        return None
    if len(bundle_groups) == 1 and len(bundle_groups[0]["buttons"]) == 1:
        return f"https://t.me/{fs_user}?start=file_{codes[0]}"
    tok = generate_short_code(10)
    await db.filestore_bundles.update_one(
        {"_id": f"grp:{tok}"},
        {"$set": {
            "codes": codes,
            "groups": bundle_groups,
            "slug": str(page_doc.get("slug") or ""),
            "title": str(page_doc.get("title") or ""),
            "created_at": datetime.datetime.now(datetime.timezone.utc),
        }},
        upsert=True,
    )
    return f"https://t.me/{fs_user}?start=grp_{tok}"

async def _broadcast_autoupdate_inner(page_doc: dict | None, client=None, new_groups: list[dict] | None = None, force: bool = False) -> int:
    import base64
    from app.utils.button_build import send_colored_message

    if not isinstance(page_doc, dict) or (not force and not page_doc.get("published")):
        return 0
    if not force:
        has_any_buttons = any(
            isinstance(g, dict) and bool(g.get("buttons"))
            for g in (page_doc.get("groups") or [])
        )
        if not has_any_buttons:
            return 0
    cfg = await get_autoupdate_config()
    if not cfg.get("channels") or (not force and not cfg.get("enabled")):
        return 0

    if client is None:
        try:
            from app.streamer.manager import session_manager
            client = getattr(session_manager, "bot_client", None)
        except Exception:
            client = None
    if client is None:
        return 0

    from app.database.connection import get_admin_base_url
    base_url = (
        (await get_admin_base_url())
        or (await get_watch_page_base_url())
        or (await get_active_cloudflare_url())
        or settings.BASE_URL
        or settings.WEBSITE_URL
        or ""
    ).rstrip("/")
    if not base_url:
        return 0

    detected_audio_label = await _detect_audio_languages(page_doc, client=client)
    all_groups_pre = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    watch_groups_pre = [g for g in all_groups_pre if str(g.get("box") or "watch").strip().lower() in ("watch", "")]
    extras = await _collect_post_extras(page_doc, watch_groups_pre or all_groups_pre)
    text = format_autoupdate_post(page_doc, base_url, detected_audio_label=detected_audio_label, extras=extras)
    slug = str(page_doc.get("slug") or "").strip()
    page_url = f"{base_url}/title/{slug}" if slug else base_url

    all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    get_files_url = await _build_autoupdate_get_files_url(page_doc, all_groups, client=client)

    # Check Force Mini App setting from runtime doc for Row 2 button
    runtime_doc = await db.site_settings.find_one({"_id": "runtime"}) or {}
    ma_bot = str(runtime_doc.get("miniapp_bot_username") or "").strip().lstrip("@")
    if runtime_doc.get("miniapp_force") and ma_bot:
        target_path = f"/title/{slug}" if slug else "/"
        b64 = base64.urlsafe_b64encode(target_path.encode("utf-8")).decode("ascii").rstrip("=")
        start_param = f"p_{b64}"
        if len(start_param) > 64:
            import secrets
            code = secrets.token_hex(4)
            try:
                await db.miniapp_handoffs.insert_one({
                    "_id": code,
                    "path": target_path[:512],
                    "created_at": datetime.datetime.now(datetime.timezone.utc),
                })
                start_param = f"h_{code}"
            except Exception:
                start_param = "web"
        stream_dl_url = f"https://t.me/{ma_bot}?start={start_param}"
        stream_btn_label = "🚀 𝗦𝗧𝗥𝗘𝗔𝗠 & 𝗗𝗢𝗪𝗡𝗟𝗢𝗔𝗗"
    else:
        stream_dl_url = page_url
        stream_btn_label = "🎬 𝗦𝗧𝗥𝗘𝗔𝗠 & 𝗗𝗢𝗪𝗡𝗟𝗢𝗔𝗗"

    kb_rows = []
    if get_files_url:
        kb_rows.append([build_button("📦 𝗚𝗘𝗧 𝗙𝗜𝗟𝗘𝗦", url=get_files_url, style="success")])
    kb_rows.append([build_button(stream_btn_label, url=stream_dl_url, style="primary")])
    kb = build_markup(kb_rows)

    season_counts, _ = _parse_seasons_and_episodes(all_groups)
    is_movie = _is_movie_doc(page_doc, sorted(season_counts.keys()))
    img_mode = cfg.get("movie_image_mode" if is_movie else "series_image_mode", "landscape")

    if img_mode == "portrait":
        img = page_doc.get("poster_path") or page_doc.get("backdrop_path") or ""
        tmdb_size = "w780"
    else:
        img = page_doc.get("backdrop_path") or page_doc.get("poster_path") or ""
        tmdb_size = "w1280"

    if img and not str(img).startswith("http"):
        img_str = str(img).strip()
        if img_str.startswith("/static/"):
            img = f"{base_url.rstrip('/')}{img_str}"
        elif img_str.startswith("/"):
            img = f"https://image.tmdb.org/t/p/{tmdb_size}{img_str}"
        else:
            img = f"https://image.tmdb.org/t/p/{tmdb_size}/{img_str}"

    sent = 0
    seen_cids: set[str] = set()
    for ch in cfg["channels"]:
        cid = ch["chat_id"]
        cid_key = str(cid).strip()
        if cid_key in seen_cids:
            continue
        seen_cids.add(cid_key)
        try:
            if img and len(text) <= 1024:
                ok_api, _, err_api = await send_colored_message(
                    settings.BOT_TOKEN,
                    cid,
                    text=text,
                    media_type="photo",
                    file_id=str(img),
                    button_rows=kb_rows,
                    parse_mode="HTML",
                )
                if ok_api:
                    sent += 1
                    continue
                logger.warning("Auto-update photo Bot API to %s failed: %s", cid, err_api)
                try:
                    await client.send_photo(chat_id=cid, photo=str(img), caption=text, reply_markup=kb, parse_mode=ParseMode.HTML)
                    sent += 1
                    continue
                except Exception:
                    pass
            ok_api2, _, _ = await send_colored_message(
                settings.BOT_TOKEN,
                cid,
                text=text,
                button_rows=kb_rows,
                parse_mode="HTML",
            )
            if ok_api2:
                sent += 1
                continue
            await client.send_message(chat_id=cid, text=text, reply_markup=kb, disable_web_page_preview=False, parse_mode=ParseMode.HTML)
            sent += 1
        except Exception as exc:
            logger.warning("Auto-update post to %s failed: %s", cid, exc)
    return sent


def _build_channel_post_link(chat_id: int, message_id: int | None, username: str | None = None) -> str | None:
    if not message_id:
        return None
    uname = str(username or "").strip().lstrip("@")
    if uname:
        return f"https://t.me/{uname}/{int(message_id)}"
    cid_str = str(chat_id)
    if cid_str.startswith("-100") and len(cid_str) > 4:
        return f"https://t.me/c/{cid_str[4:]}/{int(message_id)}"
    return None


async def _resolve_channel_direct_join_link(client, chat_id: int, username: str | None = None) -> str | None:
    uname = str(username or "").strip().lstrip("@")
    if uname:
        return f"https://t.me/{uname}"
    fallback = None
    try:
        from app.streamer.manager import session_manager
        fb = getattr(session_manager, "bot_client", None)
        if fb is not None and fb is not client and getattr(fb, "is_connected", False):
            fallback = fb
    except Exception:
        pass
    for cli in (client, fallback):
        if cli is None:
            continue
        try:
            chat = await cli.get_chat(chat_id)
            cu = getattr(chat, "username", None)
            if cu:
                return f"https://t.me/{str(cu).lstrip('@')}"
            inv_existing = getattr(chat, "invite_link", None)
            if inv_existing:
                return str(inv_existing)
            if hasattr(cli, "create_chat_invite_link"):
                try:
                    inv = await cli.create_chat_invite_link(chat_id, name="AUTOUPDATE")
                    link = str(getattr(inv, "invite_link", None) or getattr(inv, "link", None) or "")
                    if link:
                        return link
                except Exception:
                    pass
            if hasattr(cli, "export_chat_invite_link"):
                try:
                    link = str(await cli.export_chat_invite_link(chat_id) or "")
                    if link:
                        return link
                except Exception:
                    pass
        except Exception:
            continue
    return None


async def broadcast_autoupdate_and_get_post(
    page_doc: dict | None,
    client=None,
    new_groups: list[dict] | None = None,
    force: bool = False,
    random_one: bool = False,
) -> tuple[int, dict | None]:
    """Post the formatted update to configured channel(s) and return (sent_count, first_post_info).

    When random_one=True and multiple channels are configured, picks ONE channel randomly.
    """
    import random
    import base64
    from app.utils.button_build import send_colored_message

    if not isinstance(page_doc, dict) or (not force and not page_doc.get("published")):
        return 0, None
    if not force:
        has_any_buttons = any(
            isinstance(g, dict) and bool(g.get("buttons"))
            for g in (page_doc.get("groups") or [])
        )
        if not has_any_buttons:
            return 0, None
    cfg = await get_autoupdate_config()
    channels = list(cfg.get("channels") or [])
    if not channels or (not force and not cfg.get("enabled")):
        return 0, None

    if random_one and len(channels) > 1:
        channels = [random.choice(channels)]

    if client is None:
        try:
            from app.streamer.manager import session_manager
            client = getattr(session_manager, "bot_client", None)
        except Exception:
            client = None
    if client is None:
        return 0, None

    from app.database.connection import get_admin_base_url
    base_url = (
        (await get_admin_base_url())
        or (await get_watch_page_base_url())
        or (await get_active_cloudflare_url())
        or settings.BASE_URL
        or settings.WEBSITE_URL
        or ""
    ).rstrip("/")
    if not base_url:
        return 0, None

    detected_audio_label = await _detect_audio_languages(page_doc, client=client)
    all_groups_pre = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    watch_groups_pre = [g for g in all_groups_pre if str(g.get("box") or "watch").strip().lower() in ("watch", "")]
    extras = await _collect_post_extras(page_doc, watch_groups_pre or all_groups_pre)
    text = format_autoupdate_post(page_doc, base_url, detected_audio_label=detected_audio_label, extras=extras)
    slug = str(page_doc.get("slug") or "").strip()
    page_url = f"{base_url}/title/{slug}" if slug else base_url

    all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    get_files_url = await _build_autoupdate_get_files_url(page_doc, all_groups, client=client)

    runtime_doc = await db.site_settings.find_one({"_id": "runtime"}) or {}
    ma_bot = str(runtime_doc.get("miniapp_bot_username") or "").strip().lstrip("@")
    if runtime_doc.get("miniapp_force") and ma_bot:
        target_path = f"/title/{slug}" if slug else "/"
        b64 = base64.urlsafe_b64encode(target_path.encode("utf-8")).decode("ascii").rstrip("=")
        start_param = f"p_{b64}"
        if len(start_param) > 64:
            import secrets
            code = secrets.token_hex(4)
            try:
                await db.miniapp_handoffs.insert_one({
                    "_id": code,
                    "path": target_path[:512],
                    "created_at": datetime.datetime.now(datetime.timezone.utc),
                })
                start_param = f"h_{code}"
            except Exception:
                start_param = "web"
        stream_dl_url = f"https://t.me/{ma_bot}?start={start_param}"
        stream_btn_label = "🚀 𝗦𝗧𝗥𝗘𝗔𝗠 & 𝗗𝗢𝗪𝗡𝗟𝗢𝗔𝗗"
    else:
        stream_dl_url = page_url
        stream_btn_label = "🎬 𝗦𝗧𝗥𝗘𝗔𝗠 & 𝗗𝗢𝗪𝗡𝗟𝗢𝗔𝗗"

    kb_rows = []
    if get_files_url:
        kb_rows.append([build_button("📦 𝗚𝗘𝗧 𝗙𝗜𝗟𝗘𝗦", url=get_files_url, style="success")])
    kb_rows.append([build_button(stream_btn_label, url=stream_dl_url, style="primary")])
    kb = build_markup(kb_rows)

    season_counts, _ = _parse_seasons_and_episodes(all_groups)
    is_movie = _is_movie_doc(page_doc, sorted(season_counts.keys()))
    img_mode = cfg.get("movie_image_mode" if is_movie else "series_image_mode", "landscape")

    if img_mode == "portrait":
        img = page_doc.get("poster_path") or page_doc.get("backdrop_path") or ""
        tmdb_size = "w780"
    else:
        img = page_doc.get("backdrop_path") or page_doc.get("poster_path") or ""
        tmdb_size = "w1280"

    if img and not str(img).startswith("http"):
        img_str = str(img).strip()
        if img_str.startswith("/static/"):
            img = f"{base_url.rstrip('/')}{img_str}"
        elif img_str.startswith("/"):
            img = f"https://image.tmdb.org/t/p/{tmdb_size}{img_str}"
        else:
            img = f"https://image.tmdb.org/t/p/{tmdb_size}/{img_str}"

    sent = 0
    post_info: dict | None = None
    seen_cids: set[str] = set()
    for ch in channels:
        cid = int(ch["chat_id"])
        cid_key = str(cid).strip()
        if cid_key in seen_cids:
            continue
        seen_cids.add(cid_key)
        uname = ch.get("username") or None
        ch_title = str(ch.get("title") or cid)
        sent_msg_id: int | None = None
        try:
            if img and len(text) <= 1024:
                ok_api, res_api, err_api = await send_colored_message(
                    settings.BOT_TOKEN,
                    cid,
                    text=text,
                    media_type="photo",
                    file_id=str(img),
                    button_rows=kb_rows,
                    parse_mode="HTML",
                )
                if ok_api:
                    sent += 1
                    sent_msg_id = int(res_api.get("message_id")) if isinstance(res_api, dict) and res_api.get("message_id") else None
                else:
                    logger.warning("Auto-update photo Bot API to %s failed: %s", cid, err_api)
                    try:
                        m = await client.send_photo(chat_id=cid, photo=str(img), caption=text, reply_markup=kb, parse_mode=ParseMode.HTML)
                        sent += 1
                        sent_msg_id = int(getattr(m, "id", 0) or getattr(m, "message_id", 0) or 0) or None
                    except Exception:
                        pass
            if sent_msg_id is None and sent == 0:
                ok_api2, res_api2, _ = await send_colored_message(
                    settings.BOT_TOKEN,
                    cid,
                    text=text,
                    button_rows=kb_rows,
                    parse_mode="HTML",
                )
                if ok_api2:
                    sent += 1
                    sent_msg_id = int(res_api2.get("message_id")) if isinstance(res_api2, dict) and res_api2.get("message_id") else None
                else:
                    m2 = await client.send_message(chat_id=cid, text=text, reply_markup=kb, disable_web_page_preview=False, parse_mode=ParseMode.HTML)
                    sent += 1
                    sent_msg_id = int(getattr(m2, "id", 0) or getattr(m2, "message_id", 0) or 0) or None

            if sent > 0 and post_info is None:
                post_url = _build_channel_post_link(cid, sent_msg_id, uname)
                invite_url = await _resolve_channel_direct_join_link(client, cid, uname)
                post_info = {
                    "chat_id": cid,
                    "title": ch_title,
                    "username": uname,
                    "message_id": sent_msg_id,
                    "post_url": post_url,
                    "invite_url": invite_url,
                }
        except Exception as exc:
            logger.warning("Auto-update post to %s failed: %s", cid, exc)
    return sent, post_info


# === Auto MediaInfo Language Extraction & Page Backfill ===
_CANONICAL_LANG_NAMES = {
    "TEL": "Telugu", "TE": "Telugu", "TELUGU": "Telugu",
    "TAM": "Tamil", "TA": "Tamil", "TAMIL": "Tamil",
    "HIN": "Hindi", "HI": "Hindi", "HINDI": "Hindi",
    "ENG": "English", "EN": "English", "ENGLISH": "English",
    "MAL": "Malayalam", "ML": "Malayalam", "MALAYALAM": "Malayalam",
    "KAN": "Kannada", "KN": "Kannada", "KANNADA": "Kannada",
    "JPN": "Japanese", "JA": "Japanese", "JAP": "Japanese", "JAPANESE": "Japanese",
    "KOR": "Korean", "KO": "Korean", "KOREAN": "Korean",
    "CHI": "Chinese", "ZH": "Chinese", "ZHO": "Chinese", "CHINESE": "Chinese",
    "SPA": "Spanish", "ES": "Spanish", "SPANISH": "Spanish",
    "FRE": "French", "FR": "French", "FRA": "French", "FRENCH": "French",
    "GER": "German", "DE": "German", "DEU": "German", "GERMAN": "German",
    "BEN": "Bengali", "BN": "Bengali", "BENGALI": "Bengali",
    "MAR": "Marathi", "MR": "Marathi", "MARATHI": "Marathi",
    "PAN": "Punjabi", "PA": "Punjabi", "PUNJABI": "Punjabi",
    "ARA": "Arabic", "AR": "Arabic", "ARABIC": "Arabic",
    "RUS": "Russian", "RU": "Russian", "RUSSIAN": "Russian",
    "ITA": "Italian", "IT": "Italian", "ITALIAN": "Italian",
    "POR": "Portuguese", "PT": "Portuguese", "PORTUGUESE": "Portuguese",
    "IND": "Indonesian", "ID": "Indonesian", "INDONESIAN": "Indonesian",
    "THA": "Thai", "TH": "Thai", "THAI": "Thai",
    "VIE": "Vietnamese", "VI": "Vietnamese", "VIETNAMESE": "Vietnamese",
}

def _canonical_lang_name(val: str | None) -> str | None:
    if not val:
        return None
    raw = str(val).strip()
    nc = _norm_lang_code(raw)
    if nc and nc in _CANONICAL_LANG_NAMES:
        return _CANONICAL_LANG_NAMES[nc]
    key = re.sub(r"[^a-zA-Z]", "", raw).upper()
    if key in _CANONICAL_LANG_NAMES:
        return _CANONICAL_LANG_NAMES[key]
    return None

def _extract_page_short_codes(page_doc: dict) -> list[str]:
    """Return short codes ordered from LAST (most recent) watch video backward, never strictly first."""
    from app.utils.helpers import extract_short_code_from_media_url
    codes: list[str] = []
    seen = set()
    all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
    watch_groups = [g for g in all_groups if str(g.get("box") or "watch").strip().lower() in ("watch", "")]
    other_groups = [g for g in all_groups if g not in watch_groups]
    # Most recent / LAST watch video FIRST, walking backward
    ordered = list(reversed(watch_groups)) + list(reversed(other_groups))
    for g in ordered:
        for b in reversed(g.get("buttons") or []):
            if not isinstance(b, dict):
                continue
            raw_u = str(b.get("url") or "").strip()
            sc = extract_short_code_from_media_url(raw_u)
            if not sc and "start=file_" in raw_u:
                m_st = re.search(r"start=file_([A-Za-z0-9_-]{3,64})", raw_u)
                if m_st:
                    sc = m_st.group(1)
            if sc and sc not in seen:
                seen.add(sc)
                codes.append(sc)
    return codes

def _langs_from_tracks_and_name(tinfo: dict | None, filename: str = "", extra_text: str = "") -> list[str]:
    found: list[str] = []
    seen = set()
    def _add(name: str | None):
        if name and name not in seen:
            seen.add(name)
            found.append(name)
    atracks = (tinfo or {}).get("audio_tracks") or []
    if isinstance(atracks, list):
        for tr in atracks:
            if not isinstance(tr, dict):
                continue
            for cand in (tr.get("language"), tr.get("title")):
                name = _canonical_lang_name(cand)
                if name:
                    _add(name)
                    break
    for txt in (filename, extra_text):
        if not txt:
            continue
        for m in _LANG_TEXT_PAT.findall(str(txt)):
            _add(_canonical_lang_name(m))
    return found

async def extract_and_save_page_languages(page_doc: dict | None, client=None, force: bool = False, max_probe_files: int = 3) -> list[str]:
    """Extract page languages strictly from the LAST (most recently added) watch video via MediaInfo/ffprobe (falling back backward only if unavailable)."""
    if not isinstance(page_doc, dict):
        return []
    manual_raw = page_doc.get("languages")
    existing: list[str] = []
    if isinstance(manual_raw, str):
        existing = [x.strip() for x in manual_raw.split(",") if x.strip()]
    elif isinstance(manual_raw, list):
        existing = [str(x).strip() for x in manual_raw if str(x).strip()]
    if existing and not force:
        return existing

    from app.database.connection import files_col
    codes = _extract_page_short_codes(page_doc)
    detected: list[str] = []

    if codes:
        try:
            fdocs = await files_col.find({"short_code": {"$in": codes[:24]}}).to_list(24)
        except Exception:
            fdocs = []
        fmap = {d.get("short_code"): d for d in fdocs if isinstance(d, dict)}

        # Strictly prioritize the LAST (most recent) watch video on the page
        fdocs_for_probe = []
        for sc in codes[:24]:
            fdoc = fmap.get(sc)
            if not fdoc:
                continue
            tinfo = fdoc.get("tracks_info")
            langs = _langs_from_tracks_and_name(tinfo, str(fdoc.get("filename") or ""))
            if langs:
                detected = langs
                break
            if (not tinfo or tinfo.get("error")) and client is not None:
                fdocs_for_probe.append((sc, fdoc))

        # If cached tracks_info + filename had nothing, probe the LAST watch video first via ffprobe MediaInfo
        if not detected and client is not None and fdocs_for_probe:
            from app.streamer.probe import probe_tracks
            for sc, fdoc in fdocs_for_probe[:max_probe_files]:
                try:
                    cid = fdoc.get("chat_id") or fdoc.get("storage_chat_id")
                    mid = fdoc.get("message_id") or fdoc.get("storage_message_id")
                    if not cid or not mid:
                        continue
                    msg = await client.get_messages(cid, mid)
                    if isinstance(msg, list):
                        msg = msg[0] if msg else None
                    if not msg or getattr(msg, "empty", False):
                        continue
                    tinfo = await probe_tracks(client, msg, int(fdoc.get("file_size") or 0))
                    if tinfo and not tinfo.get("error"):
                        await files_col.update_one({"short_code": sc}, {"$set": {"tracks_info": tinfo}})
                        langs = _langs_from_tracks_and_name(tinfo, str(fdoc.get("filename") or ""))
                        if langs:
                            detected = langs
                            break
                except Exception as _pe:
                    logger.debug("Auto mediainfo probe skipped for %s: %s", sc, _pe)

    # Final fallback: check the LAST group/button names on the page
    if not detected:
        all_groups = [g for g in (page_doc.get("groups") or []) if isinstance(g, dict)]
        for g in reversed(all_groups[-12:]):
            extra = str(g.get("name") or "") + " " + " ".join(
                str(b.get("name") or b.get("label") or "") for b in reversed((g.get("buttons") or [])[-6:]) if isinstance(b, dict)
            )
            langs = _langs_from_tracks_and_name(None, "", extra)
            if langs:
                detected = langs
                break

    if detected and page_doc.get("slug"):
        try:
            await db.catalog_pages.update_one(
                {"slug": page_doc["slug"]},
                {"$set": {"languages": detected, "languages_auto_extracted": True}},
            )
            page_doc["languages"] = detected
        except Exception:
            pass
    return detected

async def backfill_pages_for_short_code(short_code: str, tinfo: dict | None, filename: str = "") -> int:
    """When /api/tracks probes a file, update linked catalog pages if they have no languages OR if this file is their LAST (most recent) watch video."""
    if not short_code or not tinfo or tinfo.get("error"):
        return 0
    langs = _langs_from_tracks_and_name(tinfo, filename)
    if not langs:
        return 0
    updated = 0
    try:
        cursor = db.catalog_pages.find(
            {"groups.buttons.url": {"$regex": re.escape(short_code)}},
            {"slug": 1, "languages": 1, "groups": 1, "languages_auto_extracted": 1},
        ).limit(20)
        docs = await cursor.to_list(20)
        for d in docs:
            slug = d.get("slug")
            if not slug:
                continue
            cur_langs = d.get("languages")
            has_langs = bool(cur_langs and (len(cur_langs) > 0 if isinstance(cur_langs, list) else str(cur_langs).strip()))
            codes = _extract_page_short_codes(d)
            is_last_video = bool(codes and codes[0] == short_code)
            if (not has_langs) or is_last_video:
                await db.catalog_pages.update_one(
                    {"slug": slug},
                    {"$set": {"languages": langs, "languages_auto_extracted": True}},
                )
                updated += 1
    except Exception:
        pass
    return updated

async def backfill_missing_page_languages(client=None, limit: int = 500) -> int:
    """Startup background job: find all catalog pages missing languages and auto-extract MediaInfo from their files."""
    try:
        cursor = db.catalog_pages.find(
            {
                "$or": [
                    {"languages": {"$exists": False}},
                    {"languages": None},
                    {"languages": []},
                    {"languages": ""},
                ],
            },
            {"slug": 1, "languages": 1, "groups": 1, "title": 1},
        ).limit(limit)
        rows = await cursor.to_list(limit)
    except Exception:
        return 0
    updated = 0
    for row in rows:
        try:
            langs = await extract_and_save_page_languages(row, client=client, force=False, max_probe_files=2)
            if langs:
                updated += 1
            await asyncio.sleep(0.15)
        except Exception:
            continue
    if updated:
        logger.info("Auto MediaInfo language backfill updated %s catalog pages", updated)
    return updated
