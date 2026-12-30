from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import time
from typing import List, Optional

from cbgram import Client
from cbgram.types import BotCommand

from app.database.connection import db, settings
from app.streamer.engine import invalidate_media_target_cache
from app.utils.proxies import (
    delete_proxies,
    list_working_proxies,
    mask_proxy_display,
    prune_dead_proxies,
    to_pyrogram_proxy,
)

logger = logging.getLogger(__name__)


class SessionManager:
    def __init__(self):
        self.clients: List[Client] = []
        self.bot_client: Optional[Client] = None
        self.helper_bots: dict[int, Client] = {}
        self.helper_bot_meta: dict[int, dict] = {}
        self._index = 0
        self._proxy_index = 0
        self.proxies: list[dict] = []
        self._proxy_rotate_lock = asyncio.Lock()
        self.proxy_workers: list[Client] = []
        self.panel_user_client: Optional[Client] = None
        self.panel_user_meta: dict = {}
        self._started = False

    def prepare_bot(self):
        """Create primary bot Client so handlers can be registered before start()."""
        if self.bot_client is not None:
            return
        self.bot_client = Client(
            name="HITLER YT_bot",
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            bot_token=settings.BOT_TOKEN,
            in_memory=True,
            workers=64,
            max_concurrent_transmissions=64,
        )

    async def start(self):
        if self._started and self.bot_client is not None and self.bot_client.is_connected:
            return
        self.clients.clear()
        self.helper_bots.clear()
        self.helper_bot_meta.clear()
        self.proxy_workers.clear()
        self._index = 0

        if self.bot_client is None:
            self.prepare_bot()
        await self.bot_client.start()
        logger.info("HITLER YT primary bot client started (cbgram)")
        await self.register_bot_commands()

        # Always include primary bot client in the streaming pool
        self.clients.append(self.bot_client)

        # Load working streaming proxies (helper bots & user sessions use them; primary bot stays direct)
        await self.refresh_proxies(prune=False)

        # 1. Start any exported user string sessions from SESSIONS
        raw_sessions = str(settings.SESSIONS or "").strip()
        session_strings = [
            item.strip().strip("'\"")
            for item in re.split(r"[,;\r\n]+", raw_sessions)
            if item.strip() and not item.strip().startswith("#")
        ]
        session_strings = list(dict.fromkeys(session_strings))
        for i, session_str in enumerate(session_strings):
            started_client = None
            used_user_proxy = None
            last_err = None
            for attempt in range(3):
                proxy_doc = self._next_proxy()
                kwargs = {"proxy": to_pyrogram_proxy(proxy_doc)} if proxy_doc else {}
                try:
                    client = Client(
                        name=f"HITLER YT_user_{i}",
                        api_id=settings.API_ID,
                        api_hash=settings.API_HASH,
                        session_string=session_str,
                        in_memory=True,
                        workers=128,
                        max_concurrent_transmissions=128,
                        no_updates=True,
                        **kwargs,
                    )
                    await client.start()
                    started_client = client
                    used_user_proxy = proxy_doc
                    break
                except Exception as e:
                    last_err = e
                    if proxy_doc:
                        logger.warning("User session %s failed via proxy %s (%s); pruning dead proxy", i + 1, mask_proxy_display(proxy_doc), e)
                        await self._drop_dead_proxy(proxy_doc)
                    else:
                        break
            if started_client is not None:
                setattr(started_client, '_assigned_proxy', used_user_proxy)
                self.clients.append(started_client)
                logger.info("User session %s started (cbgram)", i + 1)
            else:
                logger.error("Session %s failed: %s", i + 1, last_err)

        # 2. Start all saved helper bot tokens from MongoDB (added via /addbots) and optional HELPER_BOT_TOKENS env
        await self.load_saved_helper_bots()
        await self.load_saved_panel_session()

        # 3. Start dedicated parallel proxy worker lanes for faster streaming & downloading
        await self._rebuild_proxy_workers()

        self._started = True
        asyncio.create_task(self._warm_all_client_peers())
        if self.proxies:
            asyncio.create_task(self._startup_prune_and_rotate())
        logger.info(
            "Streaming clients ready: %d total (%d helper bots)",
            len(self.clients),
            len(self.helper_bots),
        )



    async def _warm_client_peers(self, client: Client, is_user: bool = False, chat_ids: list[int] | None = None) -> None:
        """Populate in_memory cbgram peer cache on startup so private -100... channels never fail with Peer id invalid."""
        if not client or not getattr(client, "is_connected", False):
            return
        if is_user:
            try:
                async for _ in client.get_dialogs(limit=250):
                    pass
                logger.info("Warmed user session peer cache via get_dialogs")
            except Exception as exc:
                logger.debug("User session get_dialogs warm-up skipped: %s", exc)
            return

        # Bot clients: resolve public @usernames via Bot API getChat + warm MTProto peer cache for known channels
        targets = list(chat_ids or [])
        if settings.CHANNEL_ID and int(settings.CHANNEL_ID) not in targets:
            targets.insert(0, int(settings.CHANNEL_ID))
        for cid in targets[:25]:
            try:
                await asyncio.wait_for(client.get_chat(cid), timeout=3.0)
                continue
            except Exception:
                pass
            try:
                from app.utils.button_build import tg_bot_api_call
                tok = getattr(client, "_bot_api_token", None) or getattr(client, "bot_token", None) or settings.BOT_TOKEN
                if tok:
                    d_chat = await tg_bot_api_call(tok, "getChat", {"chat_id": cid}, http_method="GET", timeout=4.0)
                    uname = (d_chat.get("result") or {}).get("username") if d_chat.get("ok") else None
                    if uname:
                        await asyncio.wait_for(client.get_chat(f"@{str(uname).lstrip('@')}"), timeout=3.0)
                        continue
            except Exception:
                pass
            if int(cid) < -1000000000000:
                try:
                    raw_cid = int(str(int(cid))[4:])
                    from cbgram.raw.functions.channels import GetChannels
                    from cbgram.raw.types import InputChannel
                    res = await asyncio.wait_for(
                        client.invoke(GetChannels(id=[InputChannel(channel_id=raw_cid, access_hash=0)])),
                        timeout=3.0,
                    )
                    for ch in (getattr(res, "chats", None) or []):
                        ah = getattr(ch, "access_hash", None)
                        if ah is not None and hasattr(client, "storage") and hasattr(client.storage, "update_peers"):
                            await client.storage.update_peers([(int(cid), ah, "channel", None, None)])
                except Exception:
                    pass

    async def _warm_all_client_peers(self) -> None:
        """Background startup peer-cache warm-up across all bots and user sessions."""
        try:
            chat_ids: list[int] = []
            seen: set[int] = set()
            if settings.CHANNEL_ID:
                try:
                    c0 = int(settings.CHANNEL_ID)
                    seen.add(c0)
                    chat_ids.append(c0)
                except (TypeError, ValueError):
                    pass
            try:
                cursor = db.files.find(
                    {},
                    {"chat_id": 1, "storage_chat_id": 1},
                ).sort("_id", -1).limit(80)
                async for doc in cursor:
                    for key in ("storage_chat_id", "chat_id"):
                        val = doc.get(key)
                        if val is None:
                            continue
                        try:
                            iv = int(val)
                        except (TypeError, ValueError):
                            continue
                        if iv < 0 and iv not in seen:
                            seen.add(iv)
                            chat_ids.append(iv)
                            if len(chat_ids) >= 25:
                                break
                    if len(chat_ids) >= 25:
                        break
            except Exception:
                pass

            tasks = []
            for c in list(self.clients):
                if c is None or not getattr(c, "is_connected", False):
                    continue
                is_u = not bool(getattr(c, "bot_token", None))
                tasks.append(self._warm_client_peers(c, is_user=is_u, chat_ids=chat_ids))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as exc:
            logger.debug("Peer warm-up skipped: %s", exc)

    def _next_proxy(self) -> Optional[dict]:
        if not self.proxies:
            return None
        item = self.proxies[self._proxy_index % len(self.proxies)]
        self._proxy_index = (self._proxy_index + 1) % len(self.proxies)
        return item

    async def _drop_dead_proxy(self, proxy_doc: dict) -> None:
        pid = proxy_doc.get("proxy_id")
        if pid:
            self.proxies = [p for p in self.proxies if p.get("proxy_id") != pid]
            try:
                await delete_proxies([proxy_doc])
            except Exception as exc:
                logger.warning("Failed deleting dead proxy from MongoDB: %s", exc)

    async def refresh_proxies(self, prune: bool = False) -> list[dict]:
        if prune:
            working, _ = await prune_dead_proxies()
            self.proxies = working
        else:
            self.proxies = await list_working_proxies()
        self._proxy_index = 0
        return self.proxies


    async def _startup_prune_and_rotate(self) -> None:
        try:
            await asyncio.sleep(3)
            _, deleted = await prune_dead_proxies(timeout=6.0)
            if deleted:
                logger.info("Startup proxy check deleted %d dead proxies; rotating helper bots", len(deleted))
                await self.apply_proxies_to_helper_bots()
        except Exception as exc:
            logger.debug("Startup proxy prune skipped: %s", exc)

    async def handle_client_proxy_failure(self, failed_client: Client) -> None:
        proxy_doc = getattr(failed_client, "_assigned_proxy", None)
        if not proxy_doc:
            return
        async with self._proxy_rotate_lock:
            # Re-check in case another coroutine already rotated this client
            cur_proxy = getattr(failed_client, "_assigned_proxy", None)
            if not cur_proxy:
                return
            await self._drop_dead_proxy(cur_proxy)
            setattr(failed_client, "_assigned_proxy", None)

            # Find if this client is a registered helper bot and restart it on the next working proxy
            found_helper = False
            for bot_id, c in list(self.helper_bots.items()):
                if c is failed_client:
                    found_helper = True
                    meta = self.helper_bot_meta.get(bot_id) or {}
                    tok = meta.get("token")
                    if tok:
                        try:
                            await self.add_helper_bot(tok, added_by=meta.get("added_by"), persist=True)
                            logger.info("Rotated helper bot %s off dead proxy onto next working proxy", bot_id)
                        except Exception as exc:
                            logger.warning("Could not rotate helper bot %s: %s", bot_id, exc)
                    break
            if not found_helper and failed_client in self.proxy_workers:
                self.proxy_workers = [w for w in self.proxy_workers if w is not failed_client]
                self.clients = [c for c in self.clients if c is not failed_client]
                try:
                    if getattr(failed_client, "is_connected", False):
                        await failed_client.stop()
                except Exception:
                    pass
                next_proxy = self._next_proxy()
                if next_proxy:
                    try:
                        w = await self._start_proxy_worker(next_proxy, slot_idx=len(self.proxy_workers))
                        if w is not None:
                            self.proxy_workers.append(w)
                            self.clients.append(w)
                            logger.info("Rotated proxy worker onto next working proxy %s", mask_proxy_display(next_proxy))
                    except Exception as exc:
                        logger.warning("Could not rotate proxy worker: %s", exc)
                invalidate_media_target_cache()

    async def _start_proxy_worker(self, proxy_doc: dict, slot_idx: int = 0, bot_token: str | None = None) -> Optional[Client]:
        tok = (bot_token or settings.BOT_TOKEN or "").strip()
        if not tok or not proxy_doc:
            return None
        worker = Client(
            name=f"proxy_worker_{slot_idx}_{int(time.time() * 1000) % 100000}",
            api_id=settings.API_ID,
            api_hash=settings.API_HASH,
            bot_token=tok,
            in_memory=True,
            workers=128,
            max_concurrent_transmissions=128,
            no_updates=True,
            proxy=to_pyrogram_proxy(proxy_doc),
        )
        try:
            await asyncio.wait_for(worker.start(), timeout=15.0)
            setattr(worker, "_assigned_proxy", proxy_doc)
            setattr(worker, "_is_proxy_worker", True)
            return worker
        except Exception as exc:
            logger.warning("Proxy worker %s failed via %s (%s); pruning dead proxy", slot_idx, mask_proxy_display(proxy_doc), exc)
            try:
                if getattr(worker, "is_connected", False):
                    await worker.stop()
            except Exception:
                pass
            await self._drop_dead_proxy(proxy_doc)
            return None

    async def _rebuild_proxy_workers(self, max_workers: int = 12) -> int:
        """Start up to max_workers parallel no_updates proxy lanes across bot tokens for max dl/stream speed."""
        for w in list(self.proxy_workers):
            self.clients = [c for c in self.clients if c is not w]
            try:
                if getattr(w, "is_connected", False):
                    await w.stop()
            except Exception:
                pass
        self.proxy_workers.clear()

        if not self.proxies or not settings.BOT_TOKEN:
            return 0

        # Pin to low-latency proxies (<350ms) when at least 4 fast ones exist; otherwise use all sorted by latency
        fast_proxies = [p for p in self.proxies if 0 < int(p.get("latency_ms") or 0) <= 350]
        pool_src = fast_proxies if len(fast_proxies) >= 4 else self.proxies

        used_ids = {
            getattr(c, "_assigned_proxy", {}).get("proxy_id")
            for c in [*self.helper_bots.values(), *self.clients]
            if getattr(c, "_assigned_proxy", None)
        }
        ordered = [p for p in pool_src if p.get("proxy_id") not in used_ids]
        if len(ordered) < max_workers:
            for p in pool_src:
                if p not in ordered:
                    ordered.append(p)
        target_count = min(max_workers, max(len(pool_src), 1))
        targets = ordered[:target_count]
        if not targets:
            return 0

        # Spread worker lanes across primary bot + helper bot tokens to multiply Telegram DC rate-limit quotas
        token_pool = [settings.BOT_TOKEN]
        for meta in self.helper_bot_meta.values():
            htok = (meta.get("token") or "").strip()
            if htok and htok not in token_pool:
                token_pool.append(htok)

        sem = asyncio.Semaphore(6)

        async def _spawn(idx: int, pdoc: dict):
            async with sem:
                tok = token_pool[idx % len(token_pool)]
                return await self._start_proxy_worker(pdoc, slot_idx=idx, bot_token=tok)

        results = await asyncio.gather(*(_spawn(i, p) for i, p in enumerate(targets)), return_exceptions=True)
        started = 0
        for res in results:
            if res is not None and not isinstance(res, Exception):
                self.proxy_workers.append(res)
                self.clients.append(res)
                started += 1
        if started:
            logger.info("Started %d parallel proxy worker lanes for streaming & downloading", started)
        return started

    async def apply_proxies_to_helper_bots(self) -> dict:
        """Reload working proxies and restart active helper bots so new/pruned proxies take effect immediately."""
        await self.refresh_proxies(prune=False)
        tokens = [
            (meta.get("token"), meta.get("added_by"))
            for meta in list(self.helper_bot_meta.values())
            if meta.get("token")
        ]
        if not tokens:
            workers_started = await self._rebuild_proxy_workers()
            invalidate_media_target_cache()
            return {"proxies": len(self.proxies), "restarted": workers_started}

        for bot_id in list(self.helper_bots.keys()):
            client = self.helper_bots.pop(bot_id, None)
            if client is not None:
                self.clients = [c for c in self.clients if c is not client]
                try:
                    if getattr(client, "is_connected", False):
                        await client.stop()
                except Exception:
                    pass
        self.helper_bot_meta.clear()

        restarted = 0
        for tok, added_by in tokens:
            try:
                await self.add_helper_bot(tok, added_by=added_by, persist=True)
                restarted += 1
            except Exception as exc:
                logger.warning("Failed restarting helper bot during proxy reload: %s", exc)
        workers_started = await self._rebuild_proxy_workers()
        invalidate_media_target_cache()
        return {"proxies": len(self.proxies), "restarted": restarted + workers_started}

    async def load_saved_helper_bots(self) -> int:
        """Load and start all helper bot tokens stored in MongoDB db.helper_bots and HELPER_BOT_TOKENS."""
        started_count = 0
        tokens_to_load: list[str] = []

        env_tokens = os.environ.get("HELPER_BOT_TOKENS", "") or os.environ.get("MULTI_TOKENS", "")
        for raw in re.split(r"[,;\s]+", env_tokens):
            tok = raw.strip().strip("'\"")
            if tok and tok != settings.BOT_TOKEN and tok not in tokens_to_load:
                tokens_to_load.append(tok)

        try:
            await db.helper_bots.create_index("bot_id", unique=True)
            cursor = db.helper_bots.find({}, {"token": 1, "bot_id": 1})
            async for doc in cursor:
                tok = str(doc.get("token") or "").strip()
                if tok and tok != settings.BOT_TOKEN and tok not in tokens_to_load:
                    tokens_to_load.append(tok)
        except Exception as exc:
            logger.warning("Could not read saved helper bots from MongoDB: %s", exc)

        sem = asyncio.Semaphore(4)
        async def _start_one(tok: str) -> int:
            async with sem:
                try:
                    await self.add_helper_bot(tok, persist=True)
                    return 1
                except Exception as exc:
                    logger.warning("Saved helper bot token failed to start: %s", exc)
                    return 0
        if tokens_to_load:
            results = await asyncio.gather(*(_start_one(t) for t in tokens_to_load))
            started_count = sum(results)

        return started_count

    async def add_helper_bot(self, token: str, added_by: int | None = None, persist: bool = True) -> dict:
        """
        Validate, start, and register a new helper bot token in the live multi-client download pool.
        """
        clean_token = str(token or "").strip().strip("'\"")
        if not re.fullmatch(r"\d{6,16}:[A-Za-z0-9_-]{30,60}", clean_token):
            raise ValueError("Invalid bot token format. Expected format: 123456789:ABCdefGHI...")

        if clean_token == settings.BOT_TOKEN:
            raise ValueError("This token is already running as the primary bot.")

        # Check if already running
        for bot_id, meta in self.helper_bot_meta.items():
            if meta.get("token") == clean_token and bot_id in self.helper_bots:
                return meta

        bot_prefix = clean_token.split(":", 1)[0]
        client = None
        used_proxy_doc = None
        last_start_err = None
        max_attempts = max(2, min(len(self.proxies) + 1, 4))
        for _ in range(max_attempts):
            proxy_doc = self._next_proxy()
            kwargs = {"proxy": to_pyrogram_proxy(proxy_doc)} if proxy_doc else {}
            candidate = Client(
                name=f"HITLER YT_helper_{bot_prefix}_{len(self.helper_bots) + 1}",
                api_id=settings.API_ID,
                api_hash=settings.API_HASH,
                bot_token=clean_token,
                in_memory=True,
                workers=64,
                max_concurrent_transmissions=64,
                no_updates=True,
                **kwargs,
            )
            try:
                await asyncio.wait_for(candidate.start(), timeout=15.0 if proxy_doc else 25.0)
                client = candidate
                used_proxy_doc = proxy_doc
                setattr(client, "_assigned_proxy", proxy_doc)
                break
            except Exception as exc:
                last_start_err = exc
                try:
                    if getattr(candidate, "is_connected", False):
                        await candidate.stop()
                except Exception:
                    pass
                if proxy_doc:
                    logger.warning("Helper bot %s failed via proxy %s (%s); pruning dead proxy", bot_prefix, mask_proxy_display(proxy_doc), exc)
                    await self._drop_dead_proxy(proxy_doc)
                else:
                    raise
        if client is None:
            raise last_start_err or RuntimeError("Failed to start helper bot")
        try:
            me = await client.get_me()
        except Exception:
            try:
                await client.stop()
            except Exception:
                pass
            raise

        bot_id = int(me.id)
        username = getattr(me, "username", "") or f"bot_{bot_id}"
        first_name = getattr(me, "first_name", "") or "Helper Bot"

        channel_ok = None
        if settings.CHANNEL_ID:
            try:
                await client.get_chat(settings.CHANNEL_ID)
                channel_ok = True
            except Exception:
                # If CHANNEL_ID is a public channel, warm up peer cache via @username from primary bot
                try:
                    if self.bot_client and getattr(self.bot_client, "is_connected", False):
                        ref_chat = await self.bot_client.get_chat(settings.CHANNEL_ID)
                        ref_uname = getattr(ref_chat, "username", None)
                        if ref_uname:
                            await client.get_chat(ref_uname)
                            channel_ok = True
                        else:
                            channel_ok = False
                    else:
                        channel_ok = False
                except Exception:
                    channel_ok = False

        # If this bot_id was already connected with an older client instance, replace it cleanly
        if bot_id in self.helper_bots:
            old_client = self.helper_bots.pop(bot_id)
            self.clients = [c for c in self.clients if c is not old_client]
            try:
                if old_client.is_connected:
                    await old_client.stop()
            except Exception:
                pass

        self.helper_bots[bot_id] = client
        if all(client is not c for c in self.clients):
            self.clients.append(client)

        now = datetime.datetime.now(datetime.timezone.utc)
        meta = {
            "bot_id": bot_id,
            "username": username,
            "first_name": first_name,
            "token": clean_token,
            "added_by": added_by,
            "channel_ok": channel_ok,
            "proxy": mask_proxy_display(used_proxy_doc) if used_proxy_doc else "",
            "updated_at": now,
        }
        self.helper_bot_meta[bot_id] = meta

        if persist:
            await db.helper_bots.update_one(
                {"bot_id": bot_id},
                {"$set": meta, "$setOnInsert": {"created_at": now}},
                upsert=True,
            )

        invalidate_media_target_cache()
        logger.info("Helper bot @%s (%d) started and added to download pool (total clients: %d, channel_ok=%s)", username, bot_id, len(self.clients), channel_ok)
        return meta

    async def remove_helper_bot(self, bot_id: int) -> bool:
        """Stop and remove a helper bot from the pool and MongoDB."""
        removed = False
        client = self.helper_bots.pop(bot_id, None)
        self.helper_bot_meta.pop(bot_id, None)
        if client is not None:
            self.clients = [c for c in self.clients if c is not client]
            try:
                if client.is_connected:
                    await client.stop()
            except Exception:
                pass
            removed = True

        invalidate_media_target_cache()
        res = await db.helper_bots.delete_one({"bot_id": int(bot_id)})
        return removed or (res.deleted_count > 0)

    def list_helper_bots(self) -> list[dict]:
        """Return metadata for all active helper bots."""
        items = []
        for bot_id, meta in self.helper_bot_meta.items():
            client = self.helper_bots.get(bot_id)
            items.append({
                "bot_id": bot_id,
                "username": meta.get("username", ""),
                "first_name": meta.get("first_name", ""),
                "connected": bool(client and getattr(client, "is_connected", False)),
                "channel_ok": meta.get("channel_ok"),
                "proxy": meta.get("proxy", ""),
            })
        return items

    async def stop(self):
        unique = {id(c): c for c in [*self.clients, *self.proxy_workers, *self.helper_bots.values(), self.bot_client] if c is not None}
        for client in unique.values():
            try:
                if client.is_connected:
                    await client.stop()
            except Exception:
                logger.exception("Error while stopping cbgram client")
        self.clients.clear()
        self.helper_bots.clear()
        self.helper_bot_meta.clear()
        self.bot_client = None
        self._started = False

    async def register_bot_commands(self) -> None:
        """Register all bot slash commands with Telegram on startup."""
        if not self.bot_client:
            return
        commands = [
            BotCommand("start", "Start / welcome & how to use"),
            BotCommand("addbots", "Add unlimited helper bot tokens for speed boost (admin)"),
            BotCommand("addproxies", "Add & verify bulk/manual streaming proxies (admin)"),
            BotCommand("panel", "Open control panel (admin)"),
            BotCommand("manage", "Edit website pages and bot settings (admin)"),
            BotCommand("baseurl", "Set public base / ngrok URL (admin)"),
            BotCommand("backendurl", "Set backend / ngrok URL (admin)"),
            BotCommand("search", "Search TMDB & publish catalog page (admin)"),
            BotCommand("categories", "Manage categories (admin)"),
            BotCommand("edit", "Open page editor (admin)"),
            BotCommand("ss", "Screenshots — reply to media"),
            BotCommand("sv", "Sample video — reply to media"),
            BotCommand("mi", "MediaInfo — reply to media or pass a download URL"),
            BotCommand("stats", "Bot statistics (admin)"),
            BotCommand("broadcast", "Broadcast message (admin)"),
            BotCommand("ban", "Ban user (admin)"),
            BotCommand("unban", "Unban user (admin)"),
            BotCommand("autodel", "Auto-delete timer (admin)"),
        ]
        try:
            await self.bot_client.set_bot_commands(commands)
            logger.info("Registered %s bot commands with Telegram", len(commands))
        except Exception as e:
            logger.warning("Failed to register bot commands: %s", e)

    def get_client(self) -> Optional[Client]:
        clients = self.get_all_clients()
        if not clients:
            return None
        client = clients[self._index % len(clients)]
        self._index = (self._index + 1) % len(clients)
        return client


    # ---------------- Panel Session String (Full-Speed Download & Streaming) ---------------- #
    @staticmethod
    def _mask_session_string(raw: str) -> str:
        s = (raw or "").strip()
        if len(s) <= 14:
            return "***"
        return f"{s[:8]}…{s[-6:]}"

    def get_panel_session_status(self) -> dict:
        c = self.panel_user_client
        connected = bool(c is not None and getattr(c, "is_connected", False))
        meta = dict(self.panel_user_meta or {})
        meta["connected"] = connected
        meta["configured"] = bool(meta.get("masked"))
        try:
            import cbcrypto  # noqa: F401
            meta["engine"] = "cbgram + cbcrypto (128 workers)"
        except Exception:
            meta["engine"] = "cbgram (128 workers)"
        return meta

    async def load_saved_panel_session(self) -> None:
        try:
            doc = await db.settings.find_one({"key": "user_session_string"}) or {}
            raw = str(doc.get("value") or "").strip()
            if not raw:
                return
            await self.apply_panel_session_string(raw, persist=False)
        except Exception as exc:
            logger.warning("Failed loading saved panel session string: %s", exc)

    async def apply_panel_session_string(self, session_str: str, persist: bool = True) -> dict:
        raw = (session_str or "").strip().strip("'\"")
        if len(raw) < 40 or any(ch.isspace() for ch in raw):
            return {"ok": False, "error": "Invalid session string format. Paste a single-line Pyrogram/cbgram session string."}

        # Test & start new user client (direct first for max speed, proxy fallback only if needed)
        new_client = None
        last_err = None
        for attempt in range(2):
            proxy_doc = None if attempt == 0 else self._next_proxy()
            kwargs = {"proxy": to_pyrogram_proxy(proxy_doc)} if proxy_doc else {}
            try:
                cand = Client(
                    name=f"panel_user_speed_{int(time.time())}",
                    api_id=settings.API_ID,
                    api_hash=settings.API_HASH,
                    session_string=raw,
                    in_memory=True,
                    workers=128,
                    max_concurrent_transmissions=128,
                    no_updates=True,
                    **kwargs,
                )
                await cand.start()
                me = await cand.get_me()
                new_client = (cand, me, proxy_doc)
                break
            except Exception as exc:
                last_err = exc
                if attempt == 0 and not self.proxies:
                    break

        if new_client is None:
            return {"ok": False, "error": f"Could not connect session string: {last_err}"}

        cand, me, used_proxy = new_client
        # Stop previous panel user client cleanly
        old = self.panel_user_client
        if old is not None:
            self.clients = [c for c in self.clients if c is not old]
            try:
                await old.stop()
            except Exception:
                pass

        setattr(cand, "_assigned_proxy", used_proxy)
        setattr(cand, "_is_panel_user_session", True)
        self.panel_user_client = cand
        is_prem = bool(getattr(me, "is_premium", False))
        name = " ".join(p for p in [getattr(me, "first_name", "") or "", getattr(me, "last_name", "") or ""] if p).strip() or "User"
        dc_id = getattr(me, "dc_id", None) or getattr(getattr(cand, "storage", None), "dc_id", None) or "?"
        meta = {
            "user_id": getattr(me, "id", None),
            "name": name,
            "username": getattr(me, "username", "") or "",
            "is_premium": is_prem,
            "dc_id": dc_id,
            "masked": self._mask_session_string(raw),
            "updated_at": datetime.datetime.utcnow().isoformat(),
        }
        self.panel_user_meta = meta

        # Place active user session FIRST in streaming pool (highest priority for speed!)
        self.clients = [c for c in self.clients if c is not cand]
        self.clients.insert(0, cand)
        try:
            invalidate_media_target_cache()
        except Exception:
            pass

        if persist:
            try:
                await db.settings.update_one(
                    {"key": "user_session_string"},
                    {"$set": {"value": raw, "meta": meta, "updated_at": datetime.datetime.utcnow()}},
                    upsert=True,
                )
            except Exception as exc:
                logger.warning("Failed persisting panel session string: %s", exc)

        logger.info(
            "Panel user session active: %s (@%s) dc=%s premium=%s",
            meta["name"], meta["username"] or "-", meta["dc_id"], is_prem,
        )
        return {"ok": True, **meta}

    async def remove_panel_session_string(self) -> None:
        old = self.panel_user_client
        self.panel_user_client = None
        self.panel_user_meta = {}
        if old is not None:
            self.clients = [c for c in self.clients if c is not old]
            try:
                await old.stop()
            except Exception:
                pass
        try:
            await db.settings.delete_one({"key": "user_session_string"})
        except Exception:
            pass
        try:
            invalidate_media_target_cache()
        except Exception:
            pass

    async def test_panel_session_string(self) -> dict:
        c = self.panel_user_client
        if c is None or not getattr(c, "is_connected", False):
            return {"ok": False, "error": "No active session string connected."}
        t0 = time.monotonic()
        try:
            me = await c.get_me()
            ms = int((time.monotonic() - t0) * 1000)
            is_prem = bool(getattr(me, "is_premium", False))
            self.panel_user_meta["is_premium"] = is_prem
            return {"ok": True, "ping_ms": ms, "is_premium": is_prem, **self.panel_user_meta}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def get_all_clients(self) -> List[Client]:
        result: List[Client] = []
        for client in ([self.panel_user_client] if self.panel_user_client is not None else []) + [*self.clients, *self.helper_bots.values(), self.bot_client]:
            if client is not None and getattr(client, "is_connected", False) and all(client is not x for x in result):
                result.append(client)
        return result


session_manager = SessionManager()
