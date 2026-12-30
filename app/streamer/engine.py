"""
High-speed Telegram media streaming & downloading for Chrome, 1DM, ADM, IDM, and external video players.
Supports:
  - GET and HEAD requests + RFC 7233 Byte Ranges (206 Partial Content)
  - True parallel sliding-window 1 MiB chunk prefetching across all /addbots helper bots
    (boosts single-connection Chrome/curl downloads AND multi-connection 1DM/IDM/ADM downloads)
  - Least-loaded per-connection client selection across all accessible bot/user sessions
  - Direct file_id streaming fallback when source messages are in private bot chats
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import OrderedDict
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from cbgram import Client

logger = logging.getLogger(__name__)

TG_CHUNK = 1024 * 1024
DEFAULT_CHUNK = 4 * TG_CHUNK
MAX_CONCURRENT_PER_CLIENT = 256
MAX_PREFETCH_WINDOW = 96
MAX_DOWNLOAD_PREFETCH_WINDOW = 256
MEDIA_TARGET_CACHE_TTL = 1800

# Maps (target_chat, target_msg, file_id) -> (list[(Client, msg)], expires_at, live_client_count)
_resolved_media_pools: dict[tuple, tuple[list[tuple[Client, object]], float, int]] = {}
_chat_usernames_cache: dict[int, str] = {}
_DIALOG_WARMED_CLIENTS: set[int] = set()
_resolved_media_lock = asyncio.Lock()
_resolution_locks: dict[tuple, asyncio.Lock] = {}

# Short-lived in-memory LRU+TTL cache for 1 MiB Telegram chunks (accelerates instant playback start, seeks & 1DM/IDM downloads)
_HOT_CHUNK_MAX_ITEMS = 512
_HOT_CHUNK_TTL = 900.0
_hot_chunk_cache: OrderedDict[tuple, tuple[bytes, float]] = OrderedDict()
_hot_chunk_lock = asyncio.Lock()
_hot_chunk_inflight: dict[tuple, asyncio.Future] = {}
_BG_PREFETCH_SEM = asyncio.Semaphore(8)


def _target_cache_key(target) -> str:
    if isinstance(target, str):
        return f"fid:{target[:48]}"
    cid = getattr(getattr(target, "chat", None), "id", None)
    mid = getattr(target, "id", None)
    if cid is not None and mid is not None:
        return f"msg:{cid}:{mid}"
    return f"obj:{id(target)}"


async def _get_hot_chunk(key: tuple) -> bytes | None:
    now = time.monotonic()
    async with _hot_chunk_lock:
        entry = _hot_chunk_cache.get(key)
        if not entry:
            return None
        data, exp = entry
        if exp < now:
            _hot_chunk_cache.pop(key, None)
            return None
        _hot_chunk_cache.move_to_end(key)
        return data


async def _put_hot_chunk(key: tuple, data: bytes) -> None:
    if not data or len(data) > TG_CHUNK + 4096:
        return
    now = time.monotonic()
    async with _hot_chunk_lock:
        _hot_chunk_cache[key] = (data, now + _HOT_CHUNK_TTL)
        _hot_chunk_cache.move_to_end(key)
        while len(_hot_chunk_cache) > _HOT_CHUNK_MAX_ITEMS:
            _hot_chunk_cache.popitem(last=False)

_work_loads: dict[int, int] = {}
_client_ewma_ms: dict[int, float] = {}
_client_slow_strikes: dict[int, int] = {}
_work_lock = asyncio.Lock()


def _record_client_latency(client: Client, elapsed_ms: float, failed: bool = False) -> None:
    cid = _cid(client)
    prev = _client_ewma_ms.get(cid, 350.0)
    if failed:
        _client_ewma_ms[cid] = min(max(prev * 2.0, 7500.0), 30000.0)
        return
    _client_ewma_ms[cid] = 0.65 * prev + 0.35 * max(10.0, elapsed_ms)
    if elapsed_ms > 6000.0 and getattr(client, '_assigned_proxy', None) is not None:
        strikes = _client_slow_strikes.get(cid, 0) + 1
        _client_slow_strikes[cid] = strikes
        if strikes >= 3:
            _client_slow_strikes[cid] = 0
            try:
                from app.streamer.manager import session_manager as _sm
                asyncio.create_task(_sm.handle_client_proxy_failure(client))
            except Exception:
                pass
    else:
        _client_slow_strikes[cid] = 0


def _pick_fastest_pair_idx(pairs: list[tuple[Client, object]], offset: int = 0) -> int:
    if len(pairs) <= 1:
        return 0
    best_idx = 0
    best_score = float('inf')
    n = len(pairs)
    for i in range(n):
        idx = (offset + i) % n
        c, _ = pairs[idx]
        if not getattr(c, 'is_connected', True):
            continue
        cid = _cid(c)
        inflight = _work_loads.get(cid, 0)
        ewma = _client_ewma_ms.get(cid, 350.0)
        score = (inflight + 1) * ewma
        if score < best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _cid(client: Client) -> int:
    return id(client)


def invalidate_media_target_cache() -> None:
    """Clear cached media-target pools so newly added/removed /addbots clients are used immediately."""
    _resolved_media_pools.clear()


async def _acquire_client(clients: list[Client]) -> Client:
    async with _work_lock:
        for c in clients:
            _work_loads.setdefault(_cid(c), 0)
        under = [(c, _work_loads[_cid(c)]) for c in clients if _work_loads[_cid(c)] < MAX_CONCURRENT_PER_CLIENT]
        if under:
            client = min(under, key=lambda x: x[1])[0]
        else:
            client = min(clients, key=lambda c: _work_loads.get(_cid(c), 0))
        _work_loads[_cid(client)] = _work_loads.get(_cid(client), 0) + 1
        return client


async def _acquire_least_loaded_pair(pairs: list[tuple[Client, object]]) -> tuple[Client, object]:
    """Pick the least-loaded connected (client, target) pair and increment its workload."""
    async with _work_lock:
        for c, _ in pairs:
            _work_loads.setdefault(_cid(c), 0)
        under = [(c, t) for c, t in pairs if _work_loads[_cid(c)] < MAX_CONCURRENT_PER_CLIENT]
        pool = under if under else pairs
        client, target = min(pool, key=lambda p: _work_loads.get(_cid(p[0]), 0))
        _work_loads[_cid(client)] = _work_loads.get(_cid(client), 0) + 1
        return client, target


async def _release_client(client: Client) -> None:
    async with _work_lock:
        k = _cid(client)
        _work_loads[k] = max(0, _work_loads.get(k, 0) - 1)


def parse_range_header(request: Request, file_size: int) -> tuple[int, int, bool]:
    """Parse HTTP Range header for Chrome, 1DM, ADM, IDM, and video players."""
    header = (request.headers.get("range") or request.headers.get("Range") or "").strip()
    if not header:
        return 0, max(file_size - 1, 0), False

    match = re.search(r"bytes=(?P<start>\d*)-(?P<end>\d*)", header, flags=re.I)
    if not match or file_size <= 0:
        return 0, max(file_size - 1, 0), False

    start_s, end_s = match.group("start"), match.group("end")
    if start_s == "" and end_s == "":
        return 0, max(file_size - 1, 0), False

    if start_s == "":
        suffix = int(end_s or 0)
        if suffix <= 0:
            raise HTTPException(
                status_code=416,
                detail="Requested range is not satisfiable",
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        start, end = max(file_size - suffix, 0), file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
        if start >= file_size or end < start:
            raise HTTPException(
                status_code=416,
                detail="Requested range is not satisfiable",
                headers={"Content-Range": f"bytes */{file_size}"},
            )
        end = min(end, file_size - 1)

    return start, end, True


def _extract_media_from_msg(msg):
    if not msg:
        return None
    return (
        getattr(msg, "document", None)
        or getattr(msg, "video", None)
        or getattr(msg, "audio", None)
        or getattr(msg, "animation", None)
        or getattr(msg, "voice", None)
        or getattr(msg, "video_note", None)
        or getattr(msg, "photo", None)
    )


async def _resolve_public_username(clients: list[Client], chat_id: int | None) -> str | None:
    if not chat_id or chat_id >= 0:
        return None
    cached = _chat_usernames_cache.get(int(chat_id))
    if cached:
        return cached
    # Try official Telegram Bot API getChat first (works even with cold in_memory MTProto peer cache)
    try:
        from app.database.connection import settings as _st
        from app.utils.button_build import tg_bot_api_call
        if getattr(_st, "BOT_TOKEN", None):
            d_chat = await tg_bot_api_call(_st.BOT_TOKEN, "getChat", {"chat_id": int(chat_id)}, http_method="GET", timeout=3.5)
            uname = (d_chat.get("result") or {}).get("username") if d_chat.get("ok") else None
            if uname:
                if len(_chat_usernames_cache) > 2000:
                    _chat_usernames_cache.clear()
                _chat_usernames_cache[int(chat_id)] = str(uname).lstrip("@")
                return _chat_usernames_cache[int(chat_id)]
    except Exception:
        pass
    for c in clients:
        if not c or not getattr(c, "is_connected", True):
            continue
        try:
            chat = await asyncio.wait_for(c.get_chat(chat_id), timeout=2.5)
            uname = getattr(chat, "username", None)
            if uname:
                if len(_chat_usernames_cache) > 2000:
                    _chat_usernames_cache.clear()
                _chat_usernames_cache[int(chat_id)] = str(uname).lstrip("@")
                return _chat_usernames_cache[int(chat_id)]
        except Exception:
            continue
    return None


async def _resolve_message(client: Client, chat_id: int | None, message_id: int | None, chat_username: str | None = None):
    if not chat_id or not message_id:
        return None
    try:
        msg = await client.get_messages(chat_id, message_id)
        if isinstance(msg, list):
            msg = msg[0] if msg else None
        if not msg:
            return None
        if _extract_media_from_msg(msg) is None and not getattr(msg, "media", None):
            return None
        return msg
    except Exception as exc:
        is_flood_wait = "flood" in type(exc).__name__.lower() or "flood_wait" in str(exc).lower()
        if is_flood_wait:
            wait = getattr(exc, "value", None) or getattr(exc, "x", None) or 1
            try:
                wait = max(1, int(float(wait)))
            except (TypeError, ValueError):
                wait = 1
            logger.warning("Telegram FloodWait while resolving %s/%s; trying another authorized session", chat_id, message_id)
            raise HTTPException(
                status_code=429,
                detail="Telegram temporarily rate-limited this session. Retry after the indicated delay.",
                headers={"Retry-After": str(wait)},
            ) from exc
        # Fresh in_memory sessions may not have the channel in their peer cache yet.
        # Warm up via @username or channels.GetChannels(access_hash=0) for private -100... channels.
        if chat_id and chat_id < 0:
            try:
                if chat_username:
                    await client.get_chat(f"@{str(chat_username).lstrip('@')}")
                else:
                    # For user sessions, a one-shot get_dialogs populates all private channel/group access hashes
                    if not getattr(client, "bot_token", None) and id(client) not in _DIALOG_WARMED_CLIENTS:
                        _DIALOG_WARMED_CLIENTS.add(id(client))
                        try:
                            async for _ in client.get_dialogs(limit=200):
                                pass
                        except Exception:
                            pass
                    try:
                        await client.get_chat(chat_id)
                    except Exception:
                        if int(chat_id) < -1000000000000:
                            raw_cid = int(str(int(chat_id))[4:])
                            from cbgram.raw.functions.channels import GetChannels
                            from cbgram.raw.types import InputChannel
                            res = await client.invoke(GetChannels(id=[InputChannel(channel_id=raw_cid, access_hash=0)]))
                            for ch in (getattr(res, "chats", None) or []):
                                ah = getattr(ch, "access_hash", None)
                                if ah is not None and hasattr(client, "storage") and hasattr(client.storage, "update_peers"):
                                    try:
                                        await client.storage.update_peers([(int(chat_id), ah, "channel", None, None)])
                                    except Exception:
                                        pass
                            await client.get_chat(chat_id)
                msg = await client.get_messages(chat_id, message_id)
                if isinstance(msg, list):
                    msg = msg[0] if msg else None
                if msg and (_extract_media_from_msg(msg) is not None or getattr(msg, "media", None)):
                    return msg
            except Exception as exc2:
                logger.debug("Peer warm-up failed for %s/%s (%s): %s", chat_id, message_id, chat_username or "private", exc2)
        logger.debug("Could not resolve Telegram message %s/%s: %s", chat_id, message_id, exc)
        return None


def _ordered_candidate_clients(
    clients: list[Client],
    bot_client: Client | None,
    chat_id: int | None,
    storage_chat_id: int | None,
) -> list[Client]:
    live = [c for c in clients if c is not None and getattr(c, "is_connected", True)]
    if bot_client is not None and getattr(bot_client, "is_connected", True) and all(bot_client is not c for c in live):
        live.append(bot_client)

    if chat_id and chat_id > 0 and not storage_chat_id and bot_client is not None:
        # A private chat with this bot is best served by its own bot session/file_id.
        return [bot_client] + [c for c in live if c is not bot_client]
    if (storage_chat_id and storage_chat_id < 0) or (chat_id and chat_id < 0):
        # Public/private groups & channels: prefer fast user session strings first, then helper bots & primary bot.
        users = [c for c in live if not getattr(c, "bot_token", None)]
        bots = [c for c in live if getattr(c, "bot_token", None)]
        return users + bots
    return live


async def _acquire_media_target(
    clients: list[Client],
    chat_id: int | None,
    message_id: int | None,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
) -> tuple[Client, object, list[tuple[Client, object]]]:
    """
    Resolve all connected clients that can access the media, cache the pool,
    and return (least_loaded_client, target, all_accessible_pairs).
    """
    candidates = _ordered_candidate_clients(clients, bot_client, chat_id, storage_chat_id)
    if not candidates:
        raise HTTPException(status_code=503, detail="No connected Telegram sessions available")

    # A file_id produced by this bot can be used directly for media in its private chat
    # when there is no mirrored storage channel.
    if file_id and chat_id and chat_id > 0 and not storage_chat_id and bot_client is not None:
        if getattr(bot_client, "is_connected", False):
            async with _work_lock:
                _work_loads[_cid(bot_client)] = _work_loads.get(_cid(bot_client), 0) + 1
            return bot_client, file_id, [(bot_client, file_id)]

    target_chat = storage_chat_id or chat_id
    target_msg = storage_message_id if storage_chat_id else message_id
    cache_key = (int(target_chat or 0), int(target_msg or 0), str(file_id or ""))
    live_count = len(candidates)

    async with _resolved_media_lock:
        key_lock = _resolution_locks.setdefault(cache_key, asyncio.Lock())

    # Single-flight resolution: simultaneous Range requests from browsers/download managers
    # share one parallel probe of all bots instead of hammering Telegram redundantly.
    async with key_lock:
        now = asyncio.get_running_loop().time()
        async with _resolved_media_lock:
            cached = _resolved_media_pools.get(cache_key)
            if cached:
                cached_pairs, expires, cached_count = cached
                connected_pairs = [
                    (c, t) for c, t in cached_pairs if getattr(c, "is_connected", False)
                ]
                # Reuse cache if TTL valid and no new helper bots were added since probing
                if expires > now and connected_pairs and cached_count == live_count:
                    chosen_c, chosen_t = await _acquire_least_loaded_pair(connected_pairs)
                    return chosen_c, chosen_t, connected_pairs
                _resolved_media_pools.pop(cache_key, None)

        rate_limited_for: list[str] = []
        storage_uname = await _resolve_public_username(candidates, storage_chat_id) if storage_chat_id else None
        source_uname = await _resolve_public_username(candidates, chat_id) if (chat_id and chat_id < 0) else None

        async def _probe(client: Client):
            try:
                msg = None
                if storage_chat_id and storage_message_id:
                    msg = await asyncio.wait_for(
                        _resolve_message(client, storage_chat_id, storage_message_id, chat_username=storage_uname), timeout=5.0
                    )
                if msg is None:
                    msg = await asyncio.wait_for(
                        _resolve_message(client, chat_id, message_id, chat_username=source_uname), timeout=5.0
                    )
                if msg is not None:
                    return (client, msg)
                if file_id and client is bot_client:
                    return (client, file_id)
            except asyncio.TimeoutError:
                logger.warning("Timed out resolving Telegram media target chat=%s message=%s", target_chat, target_msg)
            except HTTPException as exc:
                if exc.status_code == 429:
                    rate_limited_for.append((exc.headers or {}).get("Retry-After", "1"))
                logger.warning("Client could not resolve Telegram media target: %s", exc.detail)
            except Exception as exc:
                logger.warning("Client could not resolve Telegram media target: %s", exc)
            return None

        # Instant first-bot resolution: return as soon as the first accessible bot responds (<200ms)
        # while remaining helper bots finish probing in background to populate the full pool.
        probe_tasks = [asyncio.create_task(_probe(c)) for c in candidates]
        pairs: list[tuple[Client, object]] = []
        pending = set(probe_tasks)
        while pending and not pairs:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                try:
                    res = t.result()
                    if isinstance(res, tuple) and len(res) == 2:
                        pairs.append(res)
                except Exception:
                    pass
        if pending and pairs:
            async def _finish_bg_probes(rem_tasks, c_key, init_pairs, l_cnt):
                extra = []
                for rt in rem_tasks:
                    try:
                        res = await rt
                        if isinstance(res, tuple) and len(res) == 2:
                            extra.append(res)
                    except Exception:
                        pass
                if extra:
                    seen_ids = {id(c) for c, _ in init_pairs}
                    merged = list(init_pairs) + [(c, m) for c, m in extra if id(c) not in seen_ids]
                    async with _resolved_media_lock:
                        _resolved_media_pools[c_key] = (
                            merged,
                            asyncio.get_running_loop().time() + MEDIA_TARGET_CACHE_TTL,
                            l_cnt,
                        )
            asyncio.create_task(_finish_bg_probes(pending, cache_key, list(pairs), live_count))

        if pairs:
            async with _resolved_media_lock:
                _resolved_media_pools[cache_key] = (
                    pairs,
                    asyncio.get_running_loop().time() + MEDIA_TARGET_CACHE_TTL,
                    live_count,
                )
                if len(_resolved_media_pools) > 5000:
                    oldest = sorted(_resolved_media_pools.items(), key=lambda item: item[1][1])[:1000]
                    for key, _ in oldest:
                        _resolved_media_pools.pop(key, None)
            chosen_c, chosen_t = await _acquire_least_loaded_pair(pairs)
            return chosen_c, chosen_t, pairs

        if file_id and bot_client is not None and getattr(bot_client, "is_connected", False):
            async with _work_lock:
                _work_loads[_cid(bot_client)] = _work_loads.get(_cid(bot_client), 0) + 1
            return bot_client, file_id, [(bot_client, file_id)]

        if rate_limited_for:
            raise HTTPException(
                status_code=429,
                detail="All configured Telegram sessions are temporarily rate-limited. Retry shortly.",
                headers={"Retry-After": rate_limited_for[0]},
            )

        raise HTTPException(
            status_code=404,
            detail="Media is not accessible to the configured Telegram bot/user sessions. Add the bot to the source chat or configure an authorized user session with access.",
        )


async def _stream_file_chunks(
    client: Client,
    media_target,
    offset: int = 0,
    limit: int = 0,
    fast_failover: bool = True,
):
    chunk_offset = offset // TG_CHUNK
    chunk_limit = ((offset % TG_CHUNK) + limit + TG_CHUNK - 1) // TG_CHUNK if limit > 0 else 0

    max_attempts = 1 if fast_failover else 3
    for attempt in range(max_attempts):
        yielded_any = False
        try:
            async for chunk in client.stream_media(
                media_target, offset=chunk_offset, limit=chunk_limit
            ):
                if chunk:
                    yielded_any = True
                    yield bytes(chunk)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if yielded_any or fast_failover:
                logger.warning("stream_media fast failover (%s): %s", type(e).__name__, e)
                raise
            is_flood_wait = "flood" in type(e).__name__.lower() or "flood_wait" in str(e).lower()
            wait = getattr(e, "value", None) or getattr(e, "x", None)
            try:
                wait = float(wait) if wait is not None else (0.5 + attempt)
            except (TypeError, ValueError):
                wait = 0.5 + attempt
            wait = min(max(wait, 0.2), 10.0 if is_flood_wait else 3.0)
            logger.warning("stream_media retry %s (flood_wait=%s): %s (sleep %.1fs)", attempt + 1, is_flood_wait, e, wait)
            await asyncio.sleep(wait)
    raise HTTPException(status_code=502, detail="Telegram stream failed after retries")


async def _fetch_single_tg_chunk(client: Client, media_target, chunk_index: int) -> bytes:
    """Fetch a single 1 MiB Telegram chunk at `chunk_index` using `client`."""
    async with _work_lock:
        _work_loads[_cid(client)] = _work_loads.get(_cid(client), 0) + 1
    try:
        parts = []
        async for chunk in client.stream_media(media_target, offset=chunk_index, limit=1):
            if chunk:
                parts.append(bytes(chunk))
        return b"".join(parts)
    finally:
        await _release_client(client)


async def _fetch_chunk_resilient(
    pairs: list[tuple[Client, object]],
    chunk_index: int,
    preferred_idx: int,
    expected_full: bool = False,
    bypass_inflight: bool = False,
) -> bytes:
    """
    Fetch 1 MiB chunk `chunk_index`, starting with `pairs[preferred_idx % len(pairs)]`
    and failing over across other bots in `pairs` if needed.
    """
    num_pairs = len(pairs)
    max_attempts = max(num_pairs + 2, 4)
    per_chunk_timeout = 10.0 if num_pairs > 2 else (12.0 if num_pairs > 1 else 18.0)
    last_exc: Exception | None = None

    cache_k = (_target_cache_key(pairs[0][1]), int(chunk_index))
    cached_data = await _get_hot_chunk(cache_k)
    if cached_data is not None and (not expected_full or len(cached_data) >= TG_CHUNK):
        return cached_data

    owner = False
    fut = None
    if not bypass_inflight:
        async with _hot_chunk_lock:
            fut = _hot_chunk_inflight.get(cache_k)
            if fut is None:
                fut = asyncio.get_running_loop().create_future()
                _hot_chunk_inflight[cache_k] = fut
                owner = True
        if not owner and fut is not None:
            try:
                shared = await asyncio.wait_for(asyncio.shield(fut), timeout=per_chunk_timeout + 2.0)
                if shared and (not expected_full or len(shared) >= TG_CHUNK):
                    return shared
            except Exception:
                pass

    for attempt in range(max_attempts):
        client, target = pairs[(preferred_idx + attempt) % num_pairs]
        if not getattr(client, "is_connected", True):
            continue
        _t0 = time.monotonic()
        try:
            data = await asyncio.wait_for(
                _fetch_single_tg_chunk(client, target, chunk_index),
                timeout=per_chunk_timeout,
            )
            if not data:
                raise IOError(f"Empty chunk {chunk_index}")
            if expected_full and len(data) < TG_CHUNK:
                raise IOError(f"Truncated chunk {chunk_index}: {len(data)}/{TG_CHUNK}")
            _record_client_latency(client, (time.monotonic() - _t0) * 1000.0, failed=False)
            await _put_hot_chunk(cache_k, data)
            if owner and fut is not None and not fut.done():
                fut.set_result(data)
                async with _hot_chunk_lock:
                    _hot_chunk_inflight.pop(cache_k, None)
            elif bypass_inflight:
                async with _hot_chunk_lock:
                    orig_fut = _hot_chunk_inflight.pop(cache_k, None)
                    if orig_fut is not None and not orig_fut.done():
                        orig_fut.set_result(data)
            return data
        except asyncio.CancelledError:
            if owner:
                if not fut.done():
                    fut.cancel()
                async with _hot_chunk_lock:
                    _hot_chunk_inflight.pop(cache_k, None)
            raise
        except Exception as exc:
            _record_client_latency(client, (time.monotonic() - _t0) * 1000.0, failed=True)
            last_exc = exc
            err_str_low = str(exc).lower()
            is_flood = "flood" in type(exc).__name__.lower() or "flood_wait" in err_str_low
            if ("file_reference" in err_str_low or "file reference" in err_str_low) and not isinstance(target, str):
                _t_cid = getattr(getattr(target, "chat", None), "id", None)
                _t_mid = getattr(target, "id", None)
                if _t_cid and _t_mid:
                    try:
                        fresh_msg = await asyncio.wait_for(_resolve_message(client, _t_cid, _t_mid), timeout=5.0)
                        if fresh_msg is not None:
                            pairs[(preferred_idx + attempt) % num_pairs] = (client, fresh_msg)
                            logger.info("Refreshed expired FILE_REFERENCE for %s/%s mid-stream", _t_cid, _t_mid)
                            continue
                    except Exception:
                        pass
            if not is_flood and getattr(client, "_assigned_proxy", None) is not None:
                try:
                    from app.streamer.manager import session_manager as _sm
                    asyncio.create_task(_sm.handle_client_proxy_failure(client))
                except Exception:
                    pass
            if is_flood and attempt + 1 < max_attempts:
                # Immediately try another helper bot on FloodWait without sleeping!
                logger.warning("Helper bot FloodWait on chunk %s; failing over to next bot", chunk_index)
                continue
            if attempt + 1 < max_attempts:
                await asyncio.sleep(min(0.25 * (attempt + 1), 2.0))

    err = IOError(f"Failed to fetch chunk {chunk_index} across {num_pairs} clients: {last_exc}")
    if owner:
        if not fut.done():
            fut.set_exception(err)
        async with _hot_chunk_lock:
            _hot_chunk_inflight.pop(cache_k, None)
    raise err


async def _download_byte_range(client: Client, media_target, start: int, end: int, retry_limit: int = 6):
    """Yield an exact byte range and resume Telegram reads after transient interruptions."""
    if end < start:
        return

    total = end - start + 1
    sent = 0
    attempt = 0

    while sent < total:
        absolute_offset = start + sent
        remaining = total - sent
        skip = absolute_offset % TG_CHUNK
        try:
            async for chunk in _stream_file_chunks(
                client, media_target, offset=absolute_offset, limit=remaining
            ):
                if not chunk:
                    continue
                if skip:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                needed = total - sent
                if len(chunk) > needed:
                    chunk = chunk[:needed]
                if chunk:
                    sent += len(chunk)
                    yield chunk
                if sent >= total:
                    return

            if sent < total:
                raise IOError(f"Telegram stream ended early ({sent}/{total} bytes delivered)")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempt += 1
            if attempt > retry_limit:
                logger.exception("Telegram range transfer exhausted retries at byte %d/%d", sent, total)
                raise
            delay = min(0.5 * (2 ** (attempt - 1)), 8.0)
            logger.warning(
                "Resuming Telegram range at byte %d/%d (attempt %d/%d) after %s; retry in %.1fs",
                sent, total, attempt, retry_limit, type(exc).__name__, delay,
            )
            await asyncio.sleep(delay)


async def media_streamer(
    primary_client: Client,
    primary_target,
    start: int,
    end: int,
    pairs: list[tuple[Client, object]] | None = None,
    cache_key: tuple | None = None,
    is_download: bool = False,
    file_size: int = 0,
):
    """
    High-speed Telegram streaming with parallel sliding-window prefetching across helper bots (/addbots).
    - Tiny <=1 MiB ranges (metadata/moov probes) stream directly with zero overhead and instant failover.
    - Larger ranges (>1 MiB) prefetch up to MAX_PREFETCH_WINDOW 1 MiB chunks in parallel across all bots,
      dynamically adopting newly probed helper bots as background probes complete.
    """
    if end < start:
        await _release_client(primary_client)
        return

    def _current_pairs() -> list[tuple[Client, object]]:
        pool_src = None
        if cache_key is not None:
            cached = _resolved_media_pools.get(cache_key)
            if cached and cached[0]:
                pool_src = cached[0]
        raw_pairs = pool_src or pairs or [(primary_client, primary_target)]
        live = [(c, t) for c, t in raw_pairs if getattr(c, "is_connected", True)]
        if not live:
            return [(primary_client, primary_target)]
        # Keep primary_client first so initial stripe starts on the least-loaded client
        if all(id(c) != id(primary_client) for c, _ in live):
            live.insert(0, (primary_client, primary_target))
        return live

    total = end - start + 1
    active_pairs = _current_pairs()

    # MOVI_PROXY_4MB_HOT_V205: serve <=4 MiB Range requests from 1 MiB hot RAM cache + 6-chunk lookahead prefetch
    if total <= 4 * TG_CHUNK:
        first_c = start // TG_CHUNK
        last_c = end // TG_CHUNK
        try:
            cur_pairs = _current_pairs()
            # Launch ALL chunks in the requested <=4 MiB range FIRST at t=0 (zero head-of-line blocking on seeks!)
            cur_pairs_now = _current_pairs()
            chunk_tasks = {}
            for c_idx in range(first_c, last_c + 1):
                best_idx = _pick_fastest_pair_idx(cur_pairs_now, offset=(c_idx - first_c))
                chunk_tasks[c_idx] = asyncio.create_task(
                    _fetch_chunk_resilient(cur_pairs_now, c_idx, best_idx, expected_full=False)
                )
            # Schedule bounded background lookahead AFTER requested seek chunks are in flight
            # Skip lookahead on tiny (<256 KiB) header/moov/index probes and never prefetch past EOF
            max_chunk_idx = ((file_size - 1) // TG_CHUNK) if file_size > 0 else None
            if total >= 256 * 1024 or is_download:
                prefetch_cnt = 16 if is_download else 6
                for p_off in range(1, prefetch_cnt + 1):
                    p_idx = last_c + p_off
                    if max_chunk_idx is not None and p_idx > max_chunk_idx:
                        break
                    p_best = _pick_fastest_pair_idx(cur_pairs, offset=p_off)
                    p_key = (_target_cache_key(cur_pairs[p_best][1]), p_idx) if cur_pairs else None
                    if p_key and (p_key in _hot_chunk_cache or p_key in _hot_chunk_inflight):
                        continue
                    async def _bg_prefetch_one(_pairs=cur_pairs, _idx=p_idx, _best=p_best):
                        async with _BG_PREFETCH_SEM:
                            try:
                                await _fetch_chunk_resilient(_pairs, _idx, _best, expected_full=False)
                            except Exception:
                                pass
                    asyncio.create_task(_bg_prefetch_one())
            for c_idx in range(first_c, last_c + 1):
                raw = await chunk_tasks[c_idx]
                if not raw:
                    for rem_idx in range(c_idx + 1, last_c + 1):
                        t_rem = chunk_tasks.get(rem_idx)
                        if t_rem and not t_rem.done():
                            t_rem.cancel()
                    break
                c_start = c_idx * TG_CHUNK
                s_off = max(0, start - c_start)
                e_off = min(len(raw), end - c_start + 1)
                if e_off > s_off:
                    yield raw[s_off:e_off]
                if len(raw) < TG_CHUNK:
                    for rem_idx in range(c_idx + 1, last_c + 1):
                        t_rem = chunk_tasks.get(rem_idx)
                        if t_rem and not t_rem.done():
                            t_rem.cancel()
                    break
        finally:
            await _release_client(primary_client)
        return

    # True parallel sliding-window prefetching across all accessible bots
    first_chunk = start // TG_CHUNK
    last_chunk = end // TG_CHUNK
    total_chunks = last_chunk - first_chunk + 1
    def _target_window() -> int:
        n_pairs = len(_current_pairs())
        if is_download:
            return min(total_chunks, max(n_pairs * 10, 24), MAX_DOWNLOAD_PREFETCH_WINDOW)
        return min(total_chunks, max(n_pairs * 8, 16), MAX_PREFETCH_WINDOW)

    in_flight: dict[int, asyncio.Task] = {}
    next_to_schedule = first_chunk

    def _schedule(c_idx: int) -> None:
        stripe_num = c_idx - first_chunk
        cur_pairs = _current_pairs()
        best_idx = _pick_fastest_pair_idx(cur_pairs, offset=stripe_num)
        in_flight[c_idx] = asyncio.create_task(
            _fetch_chunk_resilient(
                cur_pairs,
                c_idx,
                best_idx,
                expected_full=(c_idx < last_chunk),
            )
        )

    try:
        # Priority seek head: schedule first 2 chunks immediately so cold seeks never wait behind 16-96 prefetch tasks
        _init_win = _target_window() if is_download else min(_target_window(), 2)
        while next_to_schedule <= last_chunk and len(in_flight) < _init_win:
            _schedule(next_to_schedule)
            next_to_schedule += 1

        for c_idx in range(first_chunk, last_chunk + 1):
            task = in_flight.pop(c_idx)
            # Ramp up full parallel pipeline right after the priority first seek chunk is dispatched
            if is_download or c_idx > first_chunk:
                while next_to_schedule <= last_chunk and len(in_flight) < _target_window():
                    _schedule(next_to_schedule)
                    next_to_schedule += 1

            cur_pairs_now = _current_pairs()
            if len(cur_pairs_now) > 1 and not task.done():
                try:
                    _hedge_timeout = 1.8 if is_download else 1.0
                    data = await asyncio.wait_for(asyncio.shield(task), timeout=_hedge_timeout)
                except asyncio.TimeoutError:
                    hedge_idx = _pick_fastest_pair_idx(cur_pairs_now, offset=(c_idx - first_chunk + 1))
                    hedge_task = asyncio.create_task(
                        _fetch_chunk_resilient(
                            cur_pairs_now,
                            c_idx,
                            hedge_idx,
                            expected_full=(c_idx < last_chunk),
                            bypass_inflight=True,
                        )
                    )
                    done_set, pending_set = await asyncio.wait(
                        {task, hedge_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    winner = next(iter(done_set))
                    try:
                        data = winner.result()
                        for pt in pending_set:
                            if not pt.done():
                                pt.cancel()
                        if pending_set:
                            await asyncio.gather(*pending_set, return_exceptions=True)
                    except Exception:
                        if pending_set:
                            other = next(iter(pending_set))
                            data = await other
                        else:
                            raise
            else:
                data = await task
            s_off = (start - c_idx * TG_CHUNK) if c_idx == first_chunk else 0
            e_off = (end - c_idx * TG_CHUNK + 1) if c_idx == last_chunk else len(data)
            piece = data[s_off:e_off]
            if not piece:
                raise IOError(f"Empty slice for chunk {c_idx} ({s_off}:{e_off}, len={len(data)})")
            yield piece
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Error during parallel media_streamer transfer: %s", exc)
        raise
    finally:
        if in_flight:
            for t in in_flight.values():
                if not t.done():
                    t.cancel()
            await asyncio.gather(*in_flight.values(), return_exceptions=True)
        await _release_client(primary_client)


async def get_streaming_response(
    clients: list[Client],
    chat_id: int,
    message_id: int,
    file_size: int,
    filename: str,
    mime_type: str,
    request: Request,
    chunk_size: int = DEFAULT_CHUNK,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
):
    if not clients and bot_client is None:
        raise HTTPException(status_code=503, detail="Telegram streaming session is unavailable")

    client, media_target, pairs = await _acquire_media_target(
        clients=clients,
        chat_id=chat_id,
        message_id=message_id,
        file_id=file_id,
        storage_chat_id=storage_chat_id,
        storage_message_id=storage_message_id,
        bot_client=bot_client,
    )

    try:
        if file_size <= 0 and not isinstance(media_target, str):
            media_obj = _extract_media_from_msg(media_target)
            if media_obj is not None:
                if isinstance(media_obj, (list, tuple)) and media_obj:
                    media_obj = media_obj[-1]
                file_size = int(getattr(media_obj, "file_size", 0) or 0)

        if file_size <= 0:
            await _release_client(client)
            raise HTTPException(status_code=422, detail="Media file has an invalid size")

        start, end, partial = parse_range_header(request, file_size)
    except BaseException:
        await _release_client(client)
        raise

    safe_name = re.sub(r'[\r\n/\\"]', "_", filename or "media")[:180]
    is_download = request.url.path.startswith("/dl/")
    is_stream = (
        request.url.path.startswith("/stream/")
        or request.url.path.startswith("/watch/")
        or request.url.path.startswith("/remux/")
    )
    disposition = "attachment" if is_download else "inline"
    content_type = (mime_type or "application/octet-stream").strip()
    if is_download and not content_type:
        content_type = "application/octet-stream"
    # Prefer a concrete video type for external players (VLC/MX/Kodi/etc.) when unknown
    if is_stream and (not content_type or content_type == "application/octet-stream"):
        content_type = "video/mp4"

    content_length = end - start + 1
    # Streams: no-store so proxies/players do not cache partial ranges incorrectly.
    # Full downloads may be briefly cached.
    # Cloudflare CDN Origin Range Requests require public Cache-Control + strong ETag + Accept-Ranges: bytes
    cache_control = "public, max-age=604800, s-maxage=604800, immutable, no-transform"

    headers = {
        "Content-Type": content_type,
        "Content-Length": str(content_length),
        "Content-Disposition": (
            f'{disposition}; filename="{safe_name.encode("ascii", "replace").decode("ascii")}"; filename*=UTF-8\'\'{quote(safe_name, safe="")}'
        ),
        "Accept-Ranges": "bytes",
        "Content-Encoding": "identity",
        "Cache-Control": cache_control,
        "CDN-Cache-Control": "public, max-age=604800, immutable",
        "Cloudflare-CDN-Cache-Control": "public, max-age=604800, immutable",
        "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        "Connection": "keep-alive",
        "Keep-Alive": "timeout=120, max=1000",
        "X-Content-Type-Options": "nosniff",
        "X-Accel-Buffering": "no",
        "X-Download-Options": "noopen",
        "Timing-Allow-Origin": "*",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "Range, Content-Type, Accept, Origin",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Disposition, Content-Type, ETag",
    }
    etag_src = f"{file_size}:{chat_id}:{message_id}:{file_id or ''}".encode("utf-8")
    headers["ETag"] = f'"{hashlib.md5(etag_src).hexdigest()}"'
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    status_code = 206 if partial else 200

    if request.method.upper() == "HEAD":
        await _release_client(client)
        return Response(status_code=status_code, headers=headers, media_type=content_type)

    _t_chat = storage_chat_id or chat_id
    _t_msg = storage_message_id if storage_chat_id else message_id
    _cache_key = (int(_t_chat or 0), int(_t_msg or 0), str(file_id or ""))
    return StreamingResponse(
        media_streamer(
            primary_client=client,
            primary_target=media_target,
            start=start,
            end=end,
            pairs=pairs,
            cache_key=_cache_key,
            is_download=is_download,
            file_size=file_size,
        ),
        status_code=status_code,
        headers=headers,
        media_type=content_type,
    )


def _build_ffmpeg_cmd(audio_track: int, force_aac: bool = True, start_time: float = 0.0, input_src: str = "pipe:0") -> list[str]:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-fflags", "+genpts+discardcorrupt", "-probesize", "4M", "-analyzeduration", "3000000", "-threads", "0",
    ]
    if input_src != "pipe:0":
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2"]
    if start_time and start_time > 0.5:
        cmd += ["-ss", f"{float(start_time):.2f}"]
    cmd += [
        "-i", input_src,
        "-map", "0:v:0?", "-map", f"0:a:{audio_track}?",
        "-c:v", "copy",
        "-avoid_negative_ts", "make_zero",
        "-max_muxing_queue_size", "2048",
    ]
    if force_aac:
        cmd += [
            "-af", "aresample=async=1000:min_hard_comp=0.100000:first_pts=0",
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000", "-profile:a", "aac_low",
        ]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-flush_packets", "1", "-movflags", "frag_keyframe+empty_moov+default_base_moof+faststart", "-f", "mp4", "pipe:1"]
    return cmd


async def remux_streamer(
    clients: list[Client],
    chat_id: int,
    message_id: int,
    file_size: int,
    audio_track: int = 0,
    force_aac: bool = True,
    start_time: float = 0.0,
    local_stream_url: str | None = None,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
    force_http_input: bool = False,
):
    if audio_track < 0 or audio_track > 32:
        raise HTTPException(status_code=400, detail="Invalid audio track")

    use_http_input = bool(local_stream_url and (force_http_input or (start_time and start_time > 0.5)))
    if use_http_input:
        cmd = _build_ffmpeg_cmd(audio_track, force_aac=force_aac, start_time=start_time, input_src=local_stream_url)
        logger.info("Starting fast-seek remux ffmpeg: %s", " ".join(cmd))
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            while True:
                chunk = await process.stdout.read(512 * 1024)
                if not chunk:
                    break
                yield chunk
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
            except asyncio.TimeoutError:
                stderr = b""
            if process.returncode:
                logger.error("FFmpeg fast-seek remux failed: %s", (stderr or b"").decode(errors="replace")[-1500:])
        except asyncio.CancelledError:
            raise
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            try:
                await process.wait()
            except Exception:
                pass
        return

    client, media_target, pairs = await _acquire_media_target(
        clients=clients,
        chat_id=chat_id,
        message_id=message_id,
        file_id=file_id,
        storage_chat_id=storage_chat_id,
        storage_message_id=storage_message_id,
        bot_client=bot_client,
    )

    cmd = _build_ffmpeg_cmd(audio_track, force_aac=force_aac, start_time=start_time)
    logger.info("Starting remux ffmpeg: %s", " ".join(cmd))

    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except BaseException:
        await _release_client(client)
        raise

    async def feed():
        try:
            async for chunk in media_streamer(
                primary_client=client,
                primary_target=media_target,
                start=0,
                end=max(file_size - 1, 0),
                pairs=pairs,
            ):
                if process.returncode is not None or process.stdin is None:
                    break
                process.stdin.write(chunk)
                await process.stdin.drain()
        except Exception as e:
            logger.warning("Remux feed error: %s", e)
        finally:
            if process.stdin and not process.stdin.is_closing():
                try:
                    process.stdin.close()
                except Exception:
                    pass

    feed_task = asyncio.create_task(feed())
    try:
        while True:
            chunk = await process.stdout.read(512 * 1024)
            if not chunk:
                break
            yield chunk
        await feed_task
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
        except asyncio.TimeoutError:
            stderr = b""
        if process.returncode:
            logger.error("FFmpeg remux failed: %s", (stderr or b"").decode(errors="replace")[-1500:])
    except asyncio.CancelledError:
        raise
    finally:
        if not feed_task.done():
            feed_task.cancel()
            try:
                await feed_task
            except asyncio.CancelledError:
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await process.wait()
        except Exception:
            pass


async def get_remux_response(
    clients: list[Client],
    chat_id: int,
    message_id: int,
    file_size: int,
    filename: str,
    audio_track: int = 0,
    force_aac: bool = True,
    start_time: float = 0.0,
    local_stream_url: str | None = None,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
    force_http_input: bool = False,
):
    base_name = (filename or "media").rsplit(".", 1)[0]
    safe_name = re.sub(r'[\r\n"\\]', "_", f"{base_name}.mp4")[:180]
    return StreamingResponse(
        remux_streamer(
            clients=clients,
            chat_id=chat_id,
            message_id=message_id,
            file_size=file_size,
            audio_track=audio_track,
            force_aac=force_aac,
            start_time=start_time,
            local_stream_url=local_stream_url,
            file_id=file_id,
            storage_chat_id=storage_chat_id,
            storage_message_id=storage_message_id,
            bot_client=bot_client,
            force_http_input=force_http_input,
        ),
        media_type="video/mp4",
        headers={
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "Content-Encoding": "identity",
            "Cache-Control": "no-store, no-transform",
            "Accept-Ranges": "none",
            "X-Accel-Buffering": "no",
            "X-Download-Options": "noopen",
            "Access-Control-Allow-Origin": "*",
        },
    )


async def audio_aac_streamer(
    local_stream_url: str,
    audio_track: int = 0,
    start_time: float = 0.0,
):
    if audio_track < 0 or audio_track > 32:
        raise HTTPException(status_code=400, detail="Invalid audio track")
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-fflags", "+genpts+discardcorrupt", "-probesize", "1M", "-analyzeduration", "1500000",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "2",
    ]
    if start_time and start_time > 0.2:
        cmd += ["-ss", f"{float(start_time):.2f}"]
    cmd += [
        "-i", local_stream_url,
        "-vn", "-sn", "-dn",
        "-map", f"0:a:{audio_track}?",
        "-af", "aresample=async=1000:min_hard_comp=0.100000:first_pts=0",
        "-c:a", "libmp3lame", "-b:a", "192k", "-ac", "2", "-ar", "48000",
        "-write_xing", "0", "-id3v2_version", "0",
        "-flush_packets", "1",
        "-f", "mp3", "pipe:1",
    ]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        while True:
            chunk = await process.stdout.read(8192)
            if not chunk:
                break
            yield chunk
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=10)
        except asyncio.TimeoutError:
            stderr = b""
        if process.returncode:
            logger.error("FFmpeg audio_aac_streamer failed: %s", (stderr or b"").decode(errors="replace")[-1000:])
    except asyncio.CancelledError:
        raise
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await process.wait()
        except Exception:
            pass


async def get_audio_aac_response(
    local_stream_url: str,
    audio_track: int = 0,
    start_time: float = 0.0,
):
    return StreamingResponse(
        audio_aac_streamer(
            local_stream_url=local_stream_url,
            audio_track=audio_track,
            start_time=start_time,
        ),
        media_type="audio/mpeg",
        headers={
            "Content-Type": "audio/mpeg",
            "Content-Encoding": "identity",
            "Cache-Control": "no-store, no-transform",
            "Accept-Ranges": "none",
            "X-Accel-Buffering": "no",
            "Access-Control-Allow-Origin": "*",
        },
    )


async def subtitle_streamer(
    clients: list[Client],
    chat_id: int,
    message_id: int,
    file_size: int,
    sub_track: int = 0,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
):
    if sub_track < 0 or sub_track > 64:
        raise HTTPException(status_code=400, detail="Invalid subtitle track")
    client, media_target, pairs = await _acquire_media_target(
        clients=clients,
        chat_id=chat_id,
        message_id=message_id,
        file_id=file_id,
        storage_chat_id=storage_chat_id,
        storage_message_id=storage_message_id,
        bot_client=bot_client,
    )
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-map", f"0:s:{sub_track}?",
        "-c:s", "webvtt", "-f", "webvtt", "pipe:1",
    ]
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except BaseException:
        await _release_client(client)
        raise

    async def feed():
        try:
            async for chunk in media_streamer(
                primary_client=client,
                primary_target=media_target,
                start=0,
                end=max(file_size - 1, 0),
                pairs=pairs,
            ):
                if process.returncode is not None or process.stdin is None:
                    break
                process.stdin.write(chunk)
                await process.stdin.drain()
        except Exception as e:
            logger.warning("Subtitle feed error: %s", e)
        finally:
            if process.stdin and not process.stdin.is_closing():
                try:
                    process.stdin.close()
                except Exception:
                    pass

    feed_task = asyncio.create_task(feed())
    try:
        while True:
            chunk = await process.stdout.read(128 * 1024)
            if not chunk:
                break
            yield chunk
        await feed_task
    except asyncio.CancelledError:
        raise
    finally:
        if not feed_task.done():
            feed_task.cancel()
            try:
                await feed_task
            except asyncio.CancelledError:
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await process.wait()
        except Exception:
            pass


async def get_subtitle_response(
    clients: list[Client],
    chat_id: int,
    message_id: int,
    file_size: int,
    sub_track: int = 0,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
):
    return StreamingResponse(
        subtitle_streamer(
            clients=clients,
            chat_id=chat_id,
            message_id=message_id,
            file_size=file_size,
            sub_track=sub_track,
            file_id=file_id,
            storage_chat_id=storage_chat_id,
            storage_message_id=storage_message_id,
            bot_client=bot_client,
        ),
        media_type="text/vtt; charset=utf-8",
        headers={
            "Cache-Control": "public, max-age=3600",
            "Access-Control-Allow-Origin": "*",
        },
    )


_PREWARM_RECENT: dict[str, float] = {}


async def prewarm_stream_head(
    clients: list[Client],
    chat_id: int,
    message_id: int,
    file_size: int = 0,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
    short_code: str = "",
) -> None:
    """OTT-style background prewarm: cache Chunk 0, Chunk 1, and tail moov chunk in RAM."""
    if not clients and bot_client is None:
        return
    key_id = short_code or f"{chat_id}:{message_id}:{file_id or ''}"
    now = time.monotonic()
    if now - _PREWARM_RECENT.get(key_id, 0.0) < 45.0:
        return
    if len(_PREWARM_RECENT) > 512:
        _PREWARM_RECENT.clear()
    _PREWARM_RECENT[key_id] = now

    client = None
    try:
        client, media_target, pairs = await _acquire_media_target(
            clients=clients,
            chat_id=chat_id,
            message_id=message_id,
            file_id=file_id,
            storage_chat_id=storage_chat_id,
            storage_message_id=storage_message_id,
            bot_client=bot_client,
        )
        if file_size <= 0 and not isinstance(media_target, str):
            media_obj = _extract_media_from_msg(media_target)
            if isinstance(media_obj, (list, tuple)) and media_obj:
                media_obj = media_obj[-1]
            if media_obj is not None:
                file_size = int(getattr(media_obj, "file_size", 0) or 0)

        live_pairs = [(c, t) for c, t in (pairs or [(client, media_target)]) if getattr(c, "is_connected", True)]
        if not live_pairs:
            live_pairs = [(client, media_target)]

        last_chunk = (max(0, file_size - 1) // TG_CHUNK) if file_size > 0 else 0
        # Wave 1 (priority <250ms): Chunk 0 (opening header/keyframes) + Last Chunk (MP4 moov / MKV Cues)
        wave1 = [0]
        if last_chunk > 0:
            wave1.append(last_chunk)
        await asyncio.gather(
            *[
                _fetch_chunk_resilient(
                    live_pairs,
                    c_idx,
                    _pick_fastest_pair_idx(live_pairs, offset=i),
                    expected_full=(c_idx < last_chunk),
                )
                for i, c_idx in enumerate(wave1)
            ],
            return_exceptions=True,
        )
        # Wave 2 (instant-play 8 MiB opening buffer + tail-1): zero-stutter first 15-30 seconds
        wave2 = [c for c in range(1, min(8, last_chunk + 1)) if c not in wave1]
        if last_chunk >= 8 and (last_chunk - 1) not in wave1 and (last_chunk - 1) not in wave2:
            wave2.append(last_chunk - 1)
        if wave2:
            await asyncio.gather(
                *[
                    _fetch_chunk_resilient(
                        live_pairs,
                        c_idx,
                        _pick_fastest_pair_idx(live_pairs, offset=i + 2),
                        expected_full=(c_idx < last_chunk),
                    )
                    for i, c_idx in enumerate(wave2)
                ],
                return_exceptions=True,
            )
    except Exception:
        pass
    finally:
        if client is not None:
            try:
                await _release_client(client)
            except Exception:
                pass


async def resolve_telegram_duration_fast(
    clients: list[Client],
    chat_id: int | None,
    message_id: int | None,
    file_id: str | None = None,
    storage_chat_id: int | None = None,
    storage_message_id: int | None = None,
    bot_client: Client | None = None,
) -> float:
    """Fast direct Telegram metadata lookup using cached pool or fastest session string / bot."""
    if not clients and bot_client is None:
        return 0.0
    chosen_c = None
    try:
        chosen_c, chosen_t, _ = await asyncio.wait_for(
            _acquire_media_target(
                clients=clients,
                chat_id=chat_id,
                message_id=message_id,
                file_id=file_id,
                storage_chat_id=storage_chat_id,
                storage_message_id=storage_message_id,
                bot_client=bot_client,
            ),
            timeout=4.0,
        )
        if not isinstance(chosen_t, str):
            media = _extract_media_from_msg(chosen_t)
            if media is not None:
                dur = getattr(media, "duration", None)
                if dur and float(dur) > 0.5:
                    return float(dur)
    except Exception:
        pass
    finally:
        if chosen_c is not None:
            try:
                await _release_client(chosen_c)
            except Exception:
                pass
    return 0.0
