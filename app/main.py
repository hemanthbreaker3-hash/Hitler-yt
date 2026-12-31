import hashlib
from datetime import datetime
from fastapi import FastAPI, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse, Response, StreamingResponse
from app.database.connection import (
    settings,
    files_col,
    client as mongo_client,
    create_indexes,
    load_custom_settings,
    get_active_cloudflare_url,
    get_active_vercel_website_url,
    get_active_website_url,
    db,
)
from app.streamer.manager import session_manager
from app.streamer.engine import get_streaming_response, get_remux_response, get_audio_aac_response, get_subtitle_response
from app.streamer.probe import probe_tracks
from app.bot.main import register_handlers
from app.admin.routes import router as admin_router
from app.cms import router as cms_router, get_settings, seed_categories, serialize_catalog_doc, backfill_tmdb_backdrops
from app.shorteners import (
    gate_request, verify_key, config as shortener_config, create_shortlink,
    get_key_page, is_protected_title_target, _request_origin, _is_https_request,
)
from app.utils.ngrok_tunnel import (
    apply_auto_cloudflare_url,
    start_cloudflare_auto_tunnel,
    stop_cloudflare_auto_tunnel,
)
from app.utils.helpers import is_trycloudflare_url
from app.security import (
    security_and_rate_limit_middleware,
    validate_short_code,
    validate_external_media_url,
    is_loopback_or_internal,
    get_client_ip,
    hash_visitor_id,
)
from app.analytics import (
    is_trackable_pageview,
    record_pageview,
    record_stream_request,
    record_download_request,
    start_analytics_flusher,
    stop_analytics_flusher,
)
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import asyncio
import time
import secrets
import logging
import os
os.environ.setdefault("CBGRAM_RUST_CORE", "1")
import re
import sys
from pathlib import Path

# Configure Windows Event Loop Policy for subprocess support
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup logic
    try:
        await mongo_client.admin.command("ping")
        await create_indexes()
        await load_custom_settings()
        await seed_categories()
        start_analytics_flusher(db)
        # Background: fill landscape backdrops for existing catalog pages from TMDB
        async def _bg_backfill():
            try:
                await backfill_tmdb_backdrops(limit=500)
            except Exception:
                pass
        import asyncio as _asyncio
        _asyncio.create_task(_bg_backfill())
        from app.utils.duckdns import is_duckdns_enabled_for_deployment, start_duckdns_updater, sync_and_activate_duckdns
        from app.utils.dynu import is_dynu_enabled_for_deployment, start_updater as start_dynu_updater, sync_activate as sync_dynu_activate
        from app.utils.dynv6 import is_dynv6_enabled_for_deployment, start_dynv6_updater, sync_and_activate_dynv6
        start_cloudflare_auto_tunnel()
        session_manager.prepare_bot()
        register_handlers(session_manager.bot_client)
        if getattr(settings, "BASE_URL", None):
            os.environ["BASE_URL"] = str(settings.BASE_URL).rstrip("/")

        async def _startup_background():
            if is_duckdns_enabled_for_deployment():
                try:
                    await _asyncio.wait_for(sync_and_activate_duckdns(), timeout=15.0)
                except Exception as _duck_err:
                    logger.warning("Startup DuckDNS activation skipped: %s", _duck_err)
                start_duckdns_updater()
            if is_dynu_enabled_for_deployment():
                try:
                    await _asyncio.wait_for(sync_dynu_activate(), timeout=15.0)
                except Exception as _dynu_err:
                    logger.warning("Startup Dynu activation skipped: %s", _dynu_err)
                start_dynu_updater()
            if is_dynv6_enabled_for_deployment():
                try:
                    await _asyncio.wait_for(sync_and_activate_dynv6(), timeout=15.0)
                except Exception as _dynv6_err:
                    logger.warning("Startup Dynv6 activation skipped: %s", _dynv6_err)
                start_dynv6_updater()
            try:
                await session_manager.start()
            except Exception as _sm_err:
                logger.exception("session_manager.start() failed in background startup: %s", _sm_err)
            from app.bot.main import setup_bot_commands, start_filestore_client, start_miniapp_client, refresh_runtime_admin_cache
            try:
                from app.bot.autobot import autobot_manager
                await autobot_manager.restore()
            except Exception as autobot_err:
                logger.warning("Autobot restore failed: %s", autobot_err)
            try:
                await _asyncio.wait_for(setup_bot_commands(session_manager.bot_client), timeout=12.0)
            except Exception as e:
                logger.warning("setup_bot_commands skipped/timed out: %s", e)
            try:
                await _asyncio.wait_for(refresh_runtime_admin_cache(), timeout=8.0)
            except Exception as e:
                logger.warning("Admin cache refresh failed: %s", e)
            try:
                runtime = await db.site_settings.find_one({"_id": "runtime"}) or {}
            except Exception:
                runtime = {}
            try:
                fs_token = (runtime.get("filestore_bot_token") or "").strip()
                fs_user = (runtime.get("filestore_bot_username") or "").strip().lstrip("@")
                if fs_token:
                    info = await _asyncio.wait_for(start_filestore_client(fs_token, username=fs_user or None), timeout=30.0)
                    logger.info("FileStore restore: %s", info)
            except Exception as e:
                logger.warning("Could not restore FileStore secondary bot: %s", e)
            try:
                ma_token = (runtime.get("miniapp_bot_token") or "").strip()
                ma_user = (runtime.get("miniapp_bot_username") or "").strip().lstrip("@")
                if ma_token:
                    ma_info = await _asyncio.wait_for(start_miniapp_client(ma_token, username=ma_user or None), timeout=30.0)
                    logger.info("Mini App bot restore: %s", ma_info)
            except Exception as e:
                logger.warning("Could not restore Mini App bot: %s", e)
            try:
                from app.utils.autoupdate import backfill_missing_page_languages
                _asyncio.create_task(backfill_missing_page_languages(client=session_manager.bot_client, limit=500))
            except Exception as _bl_err:
                logger.warning("Language MediaInfo backfill skipped: %s", _bl_err)

        _asyncio.create_task(_startup_background())
        # Background retry if FileStore or Mini App bot hit transient FloodWait/network error on startup
        async def _retry_secondary_bots():
            for _attempt in range(3):
                await _asyncio.sleep(20)
                try:
                    rt = await db.site_settings.find_one({"_id": "runtime"}) or {}
                    from app.bot.main import _filestore_client, _miniapp_client, start_filestore_client, start_miniapp_client
                    fs_t = (rt.get("filestore_bot_token") or "").strip()
                    fs_u = (rt.get("filestore_bot_username") or "").strip().lstrip("@")
                    if fs_t and _filestore_client is None:
                        await start_filestore_client(fs_t, username=fs_u or None)
                    ma_t = (rt.get("miniapp_bot_token") or "").strip()
                    ma_u = (rt.get("miniapp_bot_username") or "").strip().lstrip("@")
                    if ma_t and _miniapp_client is None:
                        await start_miniapp_client(ma_t, username=ma_u or None)
                    if (not fs_t or _filestore_client is not None) and (not ma_t or _miniapp_client is not None):
                        break
                except Exception:
                    pass
        _asyncio.create_task(_retry_secondary_bots())
        if getattr(settings, "BASE_URL", None):
            os.environ["BASE_URL"] = str(settings.BASE_URL).rstrip("/")
        try:
            import cbcrypto as _cbcrypto
            _cb_backend = _cbcrypto.backend() if hasattr(_cbcrypto, "backend") else "rust"
        except Exception:
            _cb_backend = "fallback"
        logger.info("HITLER YT service started (cbgram>=3.1.11 + cbcrypto>=0.8.4 Rust core: %s)", _cb_backend)
        yield
    finally:
        try:
            from app.bot.main import stop_filestore_client, stop_miniapp_client
            await stop_filestore_client()
            await stop_miniapp_client()
        except Exception:
            pass
        from app.utils.duckdns import stop_duckdns_updater
        from app.utils.dynu import stop_updater as stop_dynu_updater
        from app.utils.dynv6 import stop_dynv6_updater
        await stop_duckdns_updater()
        await stop_dynu_updater()
        await stop_dynv6_updater()
        await stop_cloudflare_auto_tunnel()
        await stop_analytics_flusher(db)
        try:
            from app.bot.autobot import autobot_manager
            await autobot_manager.stop_all()
        except Exception as _ab_stop_err:
            logger.debug("Autobot shutdown warning: %s", _ab_stop_err)
        await session_manager.stop()
        mongo_client.close()
        logger.info("HITLER YT service stopped")


app = FastAPI(title="HITLER YT Media & Anime Service", lifespan=lifespan)


@app.middleware("http")
async def auto_cloudflare_and_vercel_routing_middleware(request: Request, call_next):
    """
    1. Automatically detect any incoming *.ngrok-free.app Host header, save it to MongoDB,
       and replace all catalog button URL domains with that ngrok public URL.
    2. If a user accesses website-only catalog pages (/, /search, /title/*) on a ngrok-free.app
       hostname and a Vercel website URL is registered, redirect them to the Vercel website.
    """
    raw_host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or ""
    ).split(",")[0].strip()

    if raw_host and is_trycloudflare_url(raw_host) and "duckdns.org" not in raw_host.lower():
        cf_url = f"https://{raw_host}"
        if cf_url != getattr(settings, "BACKEND_URL", None):
            asyncio.create_task(apply_auto_cloudflare_url(cf_url, source="incoming-request"))

        path = request.url.path
        if path in ("/", "/search") or path.startswith("/title/"):
            target_site = await get_active_website_url()
            if target_site and not target_site.rstrip("/").endswith(raw_host):
                query = f"?{request.url.query}" if request.url.query else ""
                return RedirectResponse(url=f"{target_site}{path}{query}", status_code=307)

    gated = await gate_request(request)
    if gated is not None:
        return gated

    return await call_next(request)


# Include Routers
@app.middleware("http")
async def _security_and_analytics_mw(request: Request, call_next):
    path = request.url.path or "/"
    if is_trackable_pageview(path, request.method):
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent") or ""
        vh = hash_visitor_id(ip, ua, datetime.utcnow().strftime("%Y-%m-%d"))
        ptag = "app" if request.headers.get("x-app-client") else "web"
        record_pageview(vh, ptag)
    return await security_and_rate_limit_middleware(request, call_next)


app.include_router(admin_router)
app.include_router(cms_router)

# Enable CORS with exposed Range headers for Chrome, 1DM, ADM, IDM, and web players
# Note: Do NOT enable GZipMiddleware because gzip-compressing binary /dl/ and /stream/ responses
# breaks Content-Length / 206 Partial Content byte ranges in Chrome and 1DM!
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Content-Length", "Content-Range", "Accept-Ranges", "Content-Disposition", "ETag"],
)

# Mount Static Files & Templates
APP_DIR = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.globals["BRANDING"] = settings.BRANDING
templates.env.globals["LOGO_URL"] = settings.LOGO_URL


@app.post("/verify-key")
async def verify_site_key(request: Request):
    return await verify_key(request)

@app.get("/get-key-start")
async def start_key_flow(request: Request, target: str = "/"):
    import secrets, time, random
    if not is_protected_title_target(target, request.url.hostname):
        raise HTTPException(400, "Shortener verification is available only for /title/* and /watch* pages")
    cfg = await shortener_config()
    providers = [x for x in (cfg.get("shorteners") or []) if x.get("url") and x.get("api_key")]
    if not cfg.get("enabled") or not providers:
        raise HTTPException(503, "No active shortener configured")
    provider = random.choice(providers)
    token, key = secrets.token_urlsafe(24), secrets.token_urlsafe(9)
    expiry = max(1, int(cfg.get("expiry_seconds", 300)))
    now = int(time.time())
    host = _request_origin(request)
    landing = f"{host}/get-key/{token}"
    await db.access_keys.insert_one({
        "token": token,
        "key": key,
        "target": target,
        "scope": "site",
        "verified": False,
        "from_miniapp": (
            request.query_params.get("miniapp") == "1"
            or "telegram" in (request.headers.get("user-agent") or "").lower()
            or "telegram" in (request.headers.get("x-requested-with") or "").lower()
        ),
        "created_at": now,
        "expires_at": now + expiry,
    })
    try:
        short_url = await create_shortlink(provider["url"], provider["api_key"], landing)
    except Exception as exc:
        logger.exception("Shortener API failed")
        raise HTTPException(502, f"Shortener API failed: {type(exc).__name__}: {exc}")
    return RedirectResponse(short_url, status_code=302, headers={"Cache-Control": "no-store"})

@app.get("/get-key/{token}")
async def show_generated_key(request: Request, token: str):
    return await get_key_page(request, token)

@app.get("/key-copied/{token}")
async def key_copied(request: Request, token: str):
    import time
    rec = await db.access_keys.find_one({"token": token, "expires_at": {"$gt": int(time.time())}})
    if not rec:
        raise HTTPException(410, "Key expired")
    await db.access_keys.update_one({"_id": rec["_id"]}, {"$set": {"verified": True}})
    response = RedirectResponse(rec["target"], status_code=303)
    response.set_cookie(
        "site_access",
        token,
        max_age=max(1, rec["expires_at"] - int(time.time())),
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
    )
    return response


_PWA_ICON_192_BYTES = __import__("base64").b64decode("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")
_PWA_ICON_512_BYTES = __import__("base64").b64decode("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")
_PWA_SCREENSHOT_WIDE_BYTES = __import__('base64').b64decode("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0MBDbxgAAAA1EMAAAAAI4F75YAnM6evjJcYIxgjGaIxQ4BhTBTAAAAAIYAAAABDAAAAAIIABAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAAAggF0CAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAABAAAMAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAABiBfDz413TNNONbW8SdLo5dNMwRjBGwBih8jGmCmAAAAAQwAAAAJAogH28BGb6/WCJMYIxgjEaIxQ4xlQB7HCBco4VYwRjBGM0Rghdv02gj0A7XKj8WPF6wM1vjGCM4ObPH8CzXyc4XKj5WCnh92rGiDEaIxijMUKBY0wVwA4XHCvlHCvGiDEaIxijMULQ+m2aZjCetIFe7tbO/uzfb69P7jxyHyglnynGiDEaIxijMWKM4QQL4LnDBXIr/FgxRozRGMEYjRFjFMCOGKjrQDFGjNEYwRiNEWMUwAAAAFCKoUsAAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAAAQwAAAACGAAAAEL6C5yZXxvWkqYmAAAAAElFTkSuQmCC")
_PWA_SCREENSHOT_NARROW_BYTES = __import__('base64').b64decode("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")
_PWA_OFFLINE_HTML = "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>Offline</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#07090e;color:#f5f6fa;font-family:system-ui,sans-serif;text-align:center;padding:24px}.card{max-width:360px;padding:28px;border-radius:16px;background:#121722;border:1px solid rgba(255,255,255,.1)}button{margin-top:16px;padding:10px 18px;border:0;border-radius:10px;background:#8b5cf6;color:#fff;font-weight:700;cursor:pointer}</style></head><body><div class=\"card\"><h2>You are offline</h2><p>Check your internet connection and tap Retry.</p><button onclick=\"location.reload()\">Retry</button></div></body></html>"
_PWA_MANIFEST_STR = "{\n  \"id\": \"/\",\n  \"name\": \"HITLER YT\",\n  \"short_name\": \"HYF\",\n  \"description\": \"HITLER YT \\u2014 discover & stream anime, movies, and series.\",\n  \"start_url\": \"/\",\n  \"scope\": \"/\",\n  \"display\": \"standalone\",\n  \"display_override\": [\n    \"window-controls-overlay\",\n    \"standalone\"\n  ],\n  \"orientation\": \"any\",\n  \"dir\": \"ltr\",\n  \"lang\": \"en\",\n  \"background_color\": \"#07090e\",\n  \"theme_color\": \"#07090e\",\n  \"categories\": [\n    \"entertainment\",\n    \"video\"\n  ],\n  \"prefer_related_applications\": false,\n  \"related_applications\": [],\n  \"launch_handler\": {\n    \"client_mode\": \"focus-existing\"\n  },\n  \"edge_side_panel\": {\n    \"preferred_width\": 480\n  },\n  \"share_target\": {\n    \"action\": \"/search\",\n    \"method\": \"GET\",\n    \"params\": {\n      \"title\": \"q\",\n      \"text\": \"q\"\n    }\n  },\n  \"protocol_handlers\": [\n    {\n      \"protocol\": \"web+stream\",\n      \"url\": \"/search?q=%s\"\n    }\n  ],\n  \"icons\": [\n    {\n      \"src\": \"https://i.imgur.com/Mq3gehr.jpeg\",\n      \"sizes\": \"192x192\",\n      \"type\": \"image/jpeg\",\n      \"purpose\": \"any\"\n    },\n    {\n      \"src\": \"https://i.imgur.com/Mq3gehr.jpeg\",\n      \"sizes\": \"512x512\",\n      \"type\": \"image/jpeg\",\n      \"purpose\": \"any\"\n    },\n    {\n      \"src\": \"https://i.imgur.com/Mq3gehr.jpeg\",\n      \"sizes\": \"512x512\",\n      \"type\": \"image/jpeg\",\n      \"purpose\": \"maskable\"\n    }\n  ],\n  \"screenshots\": [\n    {\n      \"src\": \"/pwa-screenshot-wide.png\",\n      \"sizes\": \"1280x720\",\n      \"type\": \"image/png\",\n      \"form_factor\": \"wide\",\n      \"label\": \"HITLER YT Home\"\n    },\n    {\n      \"src\": \"/pwa-screenshot-narrow.png\",\n      \"sizes\": \"540x720\",\n      \"type\": \"image/png\",\n      \"form_factor\": \"narrow\",\n      \"label\": \"HITLER YT Mobile\"\n    }\n  ],\n  \"shortcuts\": [\n    {\n      \"name\": \"Search Catalog\",\n      \"short_name\": \"Search\",\n      \"description\": \"Search movies, anime, and series\",\n      \"url\": \"/search\",\n      \"icons\": [\n        {\n          \"src\": \"https://i.imgur.com/Mq3gehr.jpeg\",\n          \"sizes\": \"192x192\",\n          \"type\": \"image/jpeg\"\n        }\n      ]\n    }\n  ]\n}"
_PWA_SW_STR = "const CACHE_NAME = 'stream-pwa-v4';\nconst PRECACHE_URLS = ['/offline.html'];\n\nself.addEventListener('install', (event) => {\n  event.waitUntil(\n    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)).catch(() => {}).then(() => self.skipWaiting())\n  );\n});\n\nself.addEventListener('activate', (event) => {\n  event.waitUntil(\n    caches.keys()\n      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))\n      .then(() => self.clients.claim())\n  );\n});\n\nself.addEventListener('fetch', (event) => {\n  const req = event.request;\n  if (req.method !== 'GET') return;\n  let url;\n  try { url = new URL(req.url); } catch (_) { return; }\n  if (url.origin !== self.location.origin) return;\n  const p = url.pathname;\n  if (p.startsWith('/api/') || p.startsWith('/stream/') || p.startsWith('/dl/') || p.startsWith('/remux/') || p.startsWith('/probe/') || p.startsWith('/subtitle/') || p.startsWith('/range/')) {\n    return;\n  }\n  if (req.mode === 'navigate') {\n    event.respondWith(\n      fetch(req).catch(() => caches.match('/offline.html'))\n    );\n    return;\n  }\n  if (p === '/pwa-icon-192.png' || p === '/pwa-icon-512.png' || p === '/manifest.json') {\n    event.respondWith(\n      caches.match(req).then((cached) => cached || fetch(req).then((resp) => {\n        if (resp && resp.ok) {\n          const clone = resp.clone();\n          caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});\n        }\n        return resp;\n      }))\n    );\n  }\n});\n"


@app.get("/manifest.json")
@app.get("/manifest.webmanifest")
async def pwa_manifest():
    return Response(content=_PWA_MANIFEST_STR, media_type="application/manifest+json", headers={"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"})


@app.get("/sw.js")
async def pwa_service_worker():
    return Response(content=_PWA_SW_STR, media_type="application/javascript", headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache, no-store, must-revalidate", "Access-Control-Allow-Origin": "*"})



_PWA_APP_HTML = "<!doctype html>\n<html lang=\"en\">\n<head>\n  <meta charset=\"utf-8\">\n  <meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">\n  <meta name=\"theme-color\" content=\"#07090e\">\n  <title>Install HITLER YT (HYF) App</title>\n  <link rel=\"manifest\" href=\"/manifest.json\">\n  <link rel=\"icon\" href=\"https://i.imgur.com/Mq3gehr.jpeg\">\n  <link rel=\"apple-touch-icon\" href=\"https://i.imgur.com/Mq3gehr.jpeg\">\n  <style>\n    *{box-sizing:border-box}\n    body{margin:0;min-height:100dvh;background:radial-gradient(120% 80% at 50% 0%,rgba(255,144,0,.16),transparent 55%),#07090e;color:#f8fafc;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:flex;align-items:center;justify-content:center;padding:18px}\n    .app-card{width:100%;max-width:540px;background:rgba(15,20,32,.94);backdrop-filter:blur(20px);border:1px solid rgba(255,255,255,.12);border-radius:24px;padding:24px 20px;box-shadow:0 24px 64px rgba(0,0,0,.74)}\n    .app-head{display:flex;align-items:center;gap:16px}\n    .app-logo{width:72px;height:72px;border-radius:20px;object-fit:cover;border:2px solid rgba(255,255,255,.16);background:#0b0f19;flex:0 0 auto;box-shadow:0 10px 28px rgba(0,0,0,.5)}\n    .app-badge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:999px;background:rgba(255,144,0,.16);border:1px solid rgba(255,144,0,.4);color:#ffb26b;font-size:11px;font-weight:800;letter-spacing:.6px;text-transform:uppercase}\n    h1{margin:6px 0 4px;font-size:21px;line-height:1.2}\n    .app-sub{margin:0;color:#94a3b8;font-size:13px}\n    .app-cta{margin-top:18px;display:grid;grid-template-columns:1fr;gap:10px}\n    .app-cta-row{display:grid;grid-template-columns:1fr 1fr;gap:10px}\n    .btn-install{width:100%;height:48px;border:0;border-radius:14px;background:linear-gradient(135deg,#ff3b5c,#ff7a00);color:#fff;font-size:15px;font-weight:800;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px;box-shadow:0 12px 28px rgba(255,122,0,.32);transition:transform .14s ease}\n    .btn-install:active{transform:scale(.97)}\n    .btn-home,.btn-settings{width:100%;height:42px;border-radius:12px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.06);color:#e2e8f0;font-size:13.5px;font-weight:700;text-decoration:none;display:flex;align-items:center;justify-content:center;gap:6px;cursor:pointer}\n    .btn-settings.open{border-color:#ff3b5c;background:rgba(255,144,0,.14);color:#fff}\n    .status-pill{margin-top:12px;padding:10px 14px;border-radius:12px;background:rgba(34,197,94,.12);border:1px solid rgba(34,197,94,.35);color:#86efac;font-size:12.5px;font-weight:700;display:none;text-align:center}\n    .settings-panel{margin-top:14px;padding:16px;border-radius:16px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.12);display:none}\n    .settings-panel.open{display:block}\n    .settings-title{font-size:13.5px;font-weight:800;color:#fff;margin:0 0 12px;display:flex;align-items:center;justify-content:space-between}\n    .set-group{margin-bottom:14px}\n    .set-group:last-child{margin-bottom:0}\n    .set-label{display:block;font-size:11.5px;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px}\n    .q-pills{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}\n    .q-pill{height:36px;border-radius:10px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:#e2e8f0;font-size:12.5px;font-weight:700;cursor:pointer}\n    .q-pill.active{background:linear-gradient(135deg,#ff3b5c,#ff7a00);border-color:transparent;color:#fff;box-shadow:0 6px 16px rgba(255,122,0,.28)}\n    .lang-select{width:100%;height:42px;border-radius:12px;border:1px solid rgba(255,255,255,.16);background:#0f172a;color:#f8fafc;padding:0 12px;font-size:13.5px;font-weight:600;outline:none}\n    .set-hint{margin:8px 0 0;font-size:11.5px;color:#94a3b8;line-height:1.4}\n    .recent-box{margin-top:16px;display:none}\n    .recent-box h3{margin:0 0 8px;font-size:12.5px;color:#cbd5e1;text-transform:uppercase;letter-spacing:.5px}\n    .recent-list{display:grid;gap:8px}\n    .recent-item{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 12px;border-radius:12px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.09);color:#f8fafc;text-decoration:none;font-size:13px;font-weight:600}\n    .recent-item span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}\n    .recent-play{flex:0 0 auto;padding:4px 10px;border-radius:8px;background:rgba(255,144,0,.18);color:#ffb26b;font-size:11.5px;font-weight:800}\n    .guides{margin-top:16px;display:grid;gap:10px}\n    .guide-box{padding:12px 14px;border-radius:14px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.08)}\n    .guide-box h3{margin:0 0 5px;font-size:13px;color:#fff;display:flex;align-items:center;justify-content:space-between}\n    .guide-box p{margin:0;font-size:12px;color:#cbd5e1;line-height:1.45}\n    .feats{margin-top:14px;display:grid;grid-template-columns:1fr 1fr;gap:8px}\n    .feat{padding:9px 10px;border-radius:10px;background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.07);font-size:11.5px;color:#cbd5e1;font-weight:600}\n  </style>\n</head>\n<body>\n  <div class=\"app-card\">\n    <div class=\"app-head\">\n      <img class=\"app-logo\" src=\"https://i.imgur.com/Mq3gehr.jpeg\" alt=\"HITLER YT\">\n      <div>\n        <span class=\"app-badge\">Shortcut: HYF</span>\n        <h1>HITLER YT</h1>\n        <p class=\"app-sub\">Install app for Android, iOS, Tablet &amp; Desktop</p>\n      </div>\n    </div>\n\n    <div class=\"app-cta\">\n      <button type=\"button\" class=\"btn-install\" id=\"installAppBtn\">📲 Install HYF App Now</button>\n      <div class=\"app-cta-row\">\n        <a class=\"btn-home\" href=\"/\">▶ Open Web Player</a>\n        <button type=\"button\" class=\"btn-settings open\" id=\"toggleSettingsBtn\">⚙️ App Settings</button>\n      </div>\n    </div>\n    <div class=\"status-pill\" id=\"appStatusPill\"></div>\n\n    <div class=\"settings-panel open\" id=\"appSettingsPanel\">\n      <div class=\"settings-title\">\n        <span>⚙️ Default Playback Settings</span>\n        <span id=\"settingsSavedTag\" style=\"font-size:11px;color:#86efac;opacity:0;transition:opacity .2s\">Saved ✓</span>\n      </div>\n      <div class=\"set-group\">\n        <span class=\"set-label\">Default Video Quality</span>\n        <div class=\"q-pills\" id=\"appQualityPills\">\n          <button type=\"button\" class=\"q-pill\" data-q=\"auto\">Auto</button>\n          <button type=\"button\" class=\"q-pill\" data-q=\"480p\">480p</button>\n          <button type=\"button\" class=\"q-pill\" data-q=\"720p\">720p</button>\n          <button type=\"button\" class=\"q-pill\" data-q=\"1080p\">1080p</button>\n        </div>\n      </div>\n      <div class=\"set-group\">\n        <label class=\"set-label\" for=\"appLangSelect\">Default Audio Language</label>\n        <select class=\"lang-select\" id=\"appLangSelect\"><option value=\"auto\">Auto (First Audio Track)</option><option value=\"english\">English</option><option value=\"hindi\">Hindi (हिन्दी)</option><option value=\"telugu\">Telugu (తెలుగు)</option><option value=\"tamil\">Tamil (தமிழ்)</option><option value=\"malayalam\">Malayalam (മലയാളം)</option><option value=\"kannada\">Kannada (ಕನ್ನಡ)</option><option value=\"bengali\">Bengali (বাংলা)</option><option value=\"marathi\">Marathi (मराठी)</option><option value=\"gujarati\">Gujarati (ગુજરાતી)</option><option value=\"punjabi\">Punjabi (ਪੰਜਾਬੀ)</option><option value=\"odia\">Odia (ଓଡ଼ିଆ)</option><option value=\"urdu\">Urdu (اردو)</option><option value=\"assamese\">Assamese (অসমীয়া)</option><option value=\"bhojpuri\">Bhojpuri (भोजपुरी)</option><option value=\"japanese\">Japanese (日本語)</option><option value=\"korean\">Korean (한국어)</option></select>\n        <p class=\"set-hint\">Applies automatically to every video in the app &amp; player. Falls back to the first available language or quality if unavailable.</p>\n      </div>\n    </div>\n\n    <div class=\"recent-box\" id=\"appRecentBox\">\n      <h3>Continue Watching</h3>\n      <div class=\"recent-list\" id=\"appRecentList\"></div>\n    </div>\n\n    <div class=\"feats\">\n      <div class=\"feat\">⚡ Instant Fullscreen Player</div>\n      <div class=\"feat\">🎧 Multi-Audio &amp; Subtitles</div>\n      <div class=\"feat\">🔊 300% Volume &amp; Brightness</div>\n      <div class=\"feat\">📱 Android, iOS &amp; PC Support</div>\n    </div>\n\n    <div class=\"guides\">\n      <div class=\"guide-box\" id=\"guideAndroid\">\n        <h3><span>Android (Chrome / Edge / Brave)</span><span>Recommended</span></h3>\n        <p>Tap <strong>Install HYF App Now</strong> above, or tap browser menu <strong>⋮ → Add to Home screen / Install app</strong>.</p>\n      </div>\n      <div class=\"guide-box\" id=\"guideIos\">\n        <h3><span>iPhone &amp; iPad (Safari)</span><span>iOS</span></h3>\n        <p>Tap the <strong>Share (⎋)</strong> button in Safari, scroll down, and tap <strong>Add to Home Screen</strong> to add <strong>HYF</strong>.</p>\n      </div>\n      <div class=\"guide-box\" id=\"guideDesktop\">\n        <h3><span>Windows / Mac / Linux / Chromebook</span><span>Desktop</span></h3>\n        <p>Tap <strong>Install HYF App Now</strong> above or click the <strong>⊕ Install</strong> icon in your browser address bar.</p>\n      </div>\n    </div>\n  </div>\n\n  <script>\n    if ('serviceWorker' in navigator) {\n      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function(){});\n    }\n    var deferredPrompt = null;\n    var btn = document.getElementById('installAppBtn');\n    var pill = document.getElementById('appStatusPill');\n    var setBtn = document.getElementById('toggleSettingsBtn');\n    var setPanel = document.getElementById('appSettingsPanel');\n    var savedTag = document.getElementById('settingsSavedTag');\n    var langSel = document.getElementById('appLangSelect');\n    var qButtons = document.querySelectorAll('#appQualityPills .q-pill');\n    var isStandalone = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;\n    var ua = navigator.userAgent || '';\n    var isIos = /iPad|iPhone|iPod/.test(ua) && !window.MSStream;\n\n    function loadAppPrefs() {\n      try { return JSON.parse(localStorage.getItem('cp_prefs_v1') || '{}'); } catch (_) { return {}; }\n    }\n    function saveAppPrefs(patch) {\n      var p = loadAppPrefs();\n      Object.keys(patch).forEach(function(k) { p[k] = patch[k]; });\n      try {\n        localStorage.setItem('cp_prefs_v1', JSON.stringify(p));\n        if (patch.defaultQuality !== undefined) {\n          if (patch.defaultQuality === 'auto') localStorage.removeItem('ddstream:pref_quality');\n          else localStorage.setItem('ddstream:pref_quality', patch.defaultQuality);\n        }\n      } catch (_) {}\n      savedTag.style.opacity = '1';\n      clearTimeout(saveAppPrefs._t);\n      saveAppPrefs._t = setTimeout(function() { savedTag.style.opacity = '0'; }, 1400);\n    }\n    function syncAppSettingsUI() {\n      var p = loadAppPrefs();\n      var q = p.defaultQuality || (localStorage.getItem('ddstream:pref_quality') || 'auto');\n      if (['auto','480p','720p','1080p'].indexOf(q) < 0) q = 'auto';\n      qButtons.forEach(function(b) {\n        b.classList.toggle('active', b.getAttribute('data-q') === q);\n      });\n      langSel.value = p.defaultLang || 'auto';\n    }\n    qButtons.forEach(function(b) {\n      b.addEventListener('click', function() {\n        saveAppPrefs({ defaultQuality: b.getAttribute('data-q') });\n        syncAppSettingsUI();\n      });\n    });\n    langSel.addEventListener('change', function() {\n      saveAppPrefs({ defaultLang: langSel.value || 'auto' });\n    });\n    setBtn.addEventListener('click', function() {\n      var open = setPanel.classList.toggle('open');\n      setBtn.classList.toggle('open', open);\n    });\n    syncAppSettingsUI();\n\n    try {\n      var rec = JSON.parse(localStorage.getItem('hyf_recent_watched_v1') || '[]');\n      if (!Array.isArray(rec) || !rec.length) rec = JSON.parse(localStorage.getItem('cp_history_v1') || '[]');\n      if (Array.isArray(rec) && rec.length) {\n        var rBox = document.getElementById('appRecentBox');\n        var rList = document.getElementById('appRecentList');\n        rec.slice(0, 4).forEach(function(item) {\n          if (!item || (!item.href && !item.code)) return;\n          var a = document.createElement('a');\n          a.className = 'recent-item';\n          a.href = item.href || ('/watch/' + encodeURIComponent(item.code));\n          var sp = document.createElement('span');\n          sp.textContent = item.title || item.code || 'Video';\n          var pl = document.createElement('span');\n          pl.className = 'recent-play';\n          pl.textContent = '▶ Play';\n          a.appendChild(sp);\n          a.appendChild(pl);\n          rList.appendChild(a);\n        });\n        if (rList.children.length) rBox.style.display = 'block';\n      }\n    } catch (_) {}\n\n    if (isStandalone) {\n      pill.style.display = 'block';\n      pill.textContent = '✓ HYF App is installed on this device!';\n      btn.textContent = '▶ Open HYF Catalog';\n      btn.onclick = function() { location.href = '/'; };\n    }\n\n    window.addEventListener('beforeinstallprompt', function(e) {\n      e.preventDefault();\n      deferredPrompt = e;\n      btn.textContent = '📲 Install HYF App Now';\n    });\n\n    window.addEventListener('appinstalled', function() {\n      deferredPrompt = null;\n      pill.style.display = 'block';\n      pill.textContent = '✓ HYF App installed! Check your Home Screen / App Drawer.';\n    });\n\n    btn.addEventListener('click', async function() {\n      if (isStandalone) { location.href = '/'; return; }\n      if (deferredPrompt) {\n        deferredPrompt.prompt();\n        var choice = await deferredPrompt.userChoice;\n        if (choice && choice.outcome === 'accepted') {\n          pill.style.display = 'block';\n          pill.textContent = '✓ Installing HYF App...';\n        }\n        deferredPrompt = null;\n      } else if (isIos) {\n        pill.style.display = 'block';\n        pill.textContent = 'On iOS Safari: tap Share (⎋) → Add to Home Screen';\n        document.getElementById('guideIos').style.borderColor = '#ff3b5c';\n      } else {\n        pill.style.display = 'block';\n        pill.textContent = 'Open browser menu (⋮) → Install app / Add to Home screen';\n      }\n    });\n  </script>\n</body>\n</html>"


@app.get("/app")
@app.get("/install")
async def pwa_install_page():
    return Response(content=_PWA_APP_HTML, media_type="text/html", headers={"Cache-Control": "public, max-age=300"})


@app.get("/offline.html")
async def pwa_offline():
    return Response(content=_PWA_OFFLINE_HTML, media_type="text/html", headers={"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"})


@app.get("/pwa-screenshot-wide.png")
async def pwa_screenshot_wide():
    return Response(content=_PWA_SCREENSHOT_WIDE_BYTES, media_type="image/png", headers={"Cache-Control": "public, max-age=604800", "Access-Control-Allow-Origin": "*"})


@app.get("/pwa-screenshot-narrow.png")
async def pwa_screenshot_narrow():
    return Response(content=_PWA_SCREENSHOT_NARROW_BYTES, media_type="image/png", headers={"Cache-Control": "public, max-age=604800", "Access-Control-Allow-Origin": "*"})


@app.get("/pwa-icon-192.png")
async def pwa_icon_192():
    return RedirectResponse(url="https://i.imgur.com/Mq3gehr.jpeg", status_code=302, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/pwa-icon-512.png")
async def pwa_icon_512():
    return RedirectResponse(url="https://i.imgur.com/Mq3gehr.jpeg", status_code=302, headers={"Cache-Control": "public, max-age=86400"})



@app.get("/api/shortener/resolve")
async def shortener_resolve(request: Request, target: str = "/"):
    from app.shorteners import config as _scfg, is_protected_target as _is_prot, create_shortlink as _cshort, _request_origin as _rorig
    import random as _rand
    if not _is_prot(target, request.url.hostname):
        return {"authorized": True, "url": target}
    cfg = await _scfg()
    providers = [x for x in (cfg.get("shorteners") or []) if isinstance(x, dict) and x.get("url") and x.get("api_key")]
    if not cfg.get("enabled") or not providers:
        return {"authorized": True, "url": target}
    now = int(time.time())
    tok = (request.cookies.get("site_access") or request.query_params.get("sa") or request.headers.get("x-site-access") or "").strip()
    if tok:
        rec = await db.access_keys.find_one({"token": tok, "expires_at": {"$gt": now}})
        if rec and rec.get("verified", True):
            return {"authorized": True, "url": target, "token": tok, "expires_at": rec.get("expires_at")}
    provider = _rand.choice(providers)
    new_token = secrets.token_urlsafe(24)
    new_key = secrets.token_urlsafe(9)
    expiry = max(1, int(cfg.get("expiry_seconds", 300)))
    landing = f"{_rorig(request)}/get-key/{new_token}"
    await db.access_keys.insert_one({
        "token": new_token,
        "key": new_key,
        "target": target,
        "scope": "site",
        "verified": False,
        "created_at": now,
        "expires_at": now + expiry,
    })
    short_url = await _cshort(provider["url"], provider["api_key"], landing)
    return {"authorized": False, "token": new_token, "short_url": short_url, "landing": landing}


@app.get("/api/shortener/status")
async def shortener_status(request: Request, token: str = ""):
    tok = (token or "").strip()
    now_ts = int(time.time())
    if not tok:
        return {"verified": False}
    rec = await db.access_keys.find_one({"token": tok, "expires_at": {"$gt": now_ts}})
    if rec and rec.get("verified", True):
        is_https = _is_https_request(request)
        resp = JSONResponse({
            "verified": True,
            "token": tok,
            "expires_at": rec.get("expires_at"),
            "target": rec.get("target") or "/",
        })
        resp.set_cookie(
            "site_access",
            tok,
            max_age=max(1, int(rec["expires_at"]) - now_ts),
            path="/",
            httponly=True,
            samesite="none" if is_https else "lax",
            secure=is_https,
        )
        return resp
    return {"verified": False}


@app.get("/health")
@app.get("/api/health")
async def health():
    mongo_status = "ok"
    try:
        await mongo_client.admin.command("ping")
    except Exception as exc:
        mongo_status = f"error:{type(exc).__name__}"
    sessions = len(session_manager.get_all_clients())
    cf_url = await get_active_cloudflare_url()
    vercel_url = await get_active_vercel_website_url()
    return {
        "status": "ok" if mongo_status == "ok" else "degraded",
        "service": "HITLER YT",
        "database": mongo_status,
        "telegram_sessions": sessions,
        "download_ready": mongo_status == "ok" and sessions > 0,
        "cloudflare_url": cf_url or "",
        "vercel_url": vercel_url or "",
    }


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse({"error": "Internal Server Error", "detail": f"{type(exc).__name__}: {exc}"}, status_code=500)

@app.get("/")
async def index(request: Request):
    initial_items = []
    initial_categories = []
    try:
        cf_base = await get_active_cloudflare_url()
        try:
            raw_items = await db.catalog_pages.find({"published": True}, {"_id": 0, "overview": 0, "groups": 0}).sort([("updated_at", -1), ("created_at", -1)]).to_list(120)
        except Exception:
            raw_items = await db.catalog_pages.find({"published": True}, {"_id": 0, "overview": 0, "groups": 0}).to_list(120)
        initial_items = []
        for r in raw_items:
            sd = serialize_catalog_doc(r, cf_base)
            sd.pop("groups", None)
            initial_items.append(sd)
        raw_cats = await db.catalog_categories.find({}, {"_id": 0}).sort("name", 1).to_list(None)
        for c in raw_cats:
            c_copy = dict(c)
            if hasattr(c_copy.get("created_at"), "isoformat"):
                c_copy["created_at"] = c_copy["created_at"].isoformat()
            initial_categories.append(c_copy)
    except Exception as exc:
        logger.warning("Could not pre-load initial catalog for index: %s", exc)

    import json as _json
    initial_items = _json.loads(_json.dumps(initial_items, default=str))
    initial_categories = _json.loads(_json.dumps(initial_categories, default=str))
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "request": request,
            "initial_items": initial_items,
            "initial_categories": initial_categories,
        },
    )


@app.api_route("/watch", methods=["GET", "HEAD"])
async def watch_page_query(request: Request):
    """Support /watch?path=<code>, /watch?code=<code>, or /watch?url=<download_url>."""
    from urllib.parse import unquote
    raw_path = (request.query_params.get("path") or request.query_params.get("code") or "").strip()
    raw_url = (request.query_params.get("url") or "").strip()
    if raw_path:
        from app.utils.helpers import extract_any_playable_short_code
        code = extract_any_playable_short_code(unquote(raw_path)) or raw_path.strip("/").split("/")[-1]
        if code:
            return await watch_page(request, code)
    if raw_url:
        from app.utils.helpers import extract_any_playable_short_code
        code = extract_any_playable_short_code(raw_url)
        if code:
            return await watch_page(request, code)
        return await watch_page(request, "ext")
    raise HTTPException(status_code=404, detail="Watch target not specified")


@app.api_route("/watch/{short_code}", methods=["GET", "HEAD"])
async def watch_page(request: Request, short_code: str):
    mix_doc = None
    if short_code == "ext":
        ext_url = (request.query_params.get("url") or "").strip()
        if not ext_url or not ext_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="Valid external media url is required")
        from app.utils.helpers import extract_any_playable_short_code as _ext_sc
        _own_sc = _ext_sc(ext_url)
        if _own_sc:
            return await watch_page(request, _own_sc)
        # Normalize Pixeldrain share URLs (/u/<id>) to direct download URLs
        _pd_m = re.match(r"^https?://(?:www\.)?pixeldrain\.com/u/([A-Za-z0-9_-]+)", ext_url, re.I)
        if _pd_m:
            ext_url = f"https://pixeldrain.com/api/file/{_pd_m.group(1)}?download"
        # Resolve GoFile share URLs (/d/<id>) to live direct video URL + metadata
        _gf_share = None
        _gf_meta = None
        if re.match(r"^https?://(?:www\.)?gofile\.io/d/[A-Za-z0-9_-]+", ext_url, re.I):
            _gf_share = ext_url
            try:
                from app.utils.gofile import resolve_gofile_share_url
                _gf_files = await resolve_gofile_share_url(ext_url, db=db)
                if _gf_files and isinstance(_gf_files, list):
                    _gf_meta = _gf_files[0]
                    if _gf_meta.get("direct_url"):
                        ext_url = str(_gf_meta["direct_url"])
            except Exception:
                pass
        import hashlib as _hl
        from urllib.parse import urlparse as _up, unquote as _uq
        ext_code = "ext_" + _hl.sha1((_gf_share or ext_url).encode("utf-8")).hexdigest()[:12]
        path_name = _uq(_up(ext_url).path.rstrip("/").split("/")[-1]) or "video.mp4"
        req_name = (request.query_params.get("name") or "").strip()
        file_data = await files_col.find_one({"short_code": ext_code})
        if not file_data:
            file_data = {
                "short_code": ext_code,
                "filename": req_name or (_gf_meta.get("name") if isinstance(_gf_meta, dict) and _gf_meta.get("name") else path_name),
                "mime_type": "video/mp4",
                "file_size": int(_gf_meta.get("size") or 0) if isinstance(_gf_meta, dict) else 0,
                "external_url": ext_url,
                "source_type": "gofile" if _gf_share else "external",
                "gofile_share_url": _gf_share or "",
                "access_count": 0,
            }
            try:
                await files_col.insert_one({
                    "file_id": ext_code,
                    "file_unique_id": ext_code,
                    "filename": file_data["filename"],
                    "mime_type": "video/mp4",
                    "file_size": 0,
                    "uploader_id": 0,
                    "created_at": datetime.utcnow(),
                    "expiry_time": None,
                    "access_count": 0,
                    "short_code": ext_code,
                    "chat_id": 0,
                    "message_id": 0,
                    "external_url": ext_url,
                })
            except Exception:
                pass
        short_code = ext_code
    elif short_code.startswith("mix_"):
        mix_doc = await db.mixbatches.find_one({"_id": short_code})
        mix_items = (mix_doc or {}).get("items") or []
        if not mix_doc or not mix_items:
            raise HTTPException(status_code=404, detail="MixBatch not found")
        try:
            g_req = max(0, min(int(request.query_params.get("g") or 0), len(mix_items) - 1))
        except (TypeError, ValueError):
            g_req = 0
        active_code = str(mix_items[g_req].get("short_code") or "")
        file_data = await files_col.find_one({"short_code": active_code})
        if not file_data:
            raise HTTPException(status_code=404, detail="Link not found")
    else:
        mix_doc = None
        file_data = await files_col.find_one({"short_code": short_code})
    if not file_data:
        raise HTTPException(status_code=404, detail="Link not found")

    # Instant anytime refresh for expired GoFile download links on /watch/<short_code>
    if file_data.get("source_type") == "gofile" and file_data.get("gofile_share_url"):
        try:
            from app.utils.gofile import refresh_gofile_file_doc
            file_data, _gf_ref = await refresh_gofile_file_doc(file_data, db=db, files_col=files_col)
            if _gf_ref:
                _FILE_META_CACHE[short_code] = (file_data, time.monotonic())
        except Exception as _gf_wexc:
            logger.debug("gofile watch refresh skipped: %s", _gf_wexc)

    cf_base = (await get_active_cloudflare_url()) or settings.BASE_URL.rstrip("/")
    player_settings = await get_settings()

    # Optional catalog title context: ?title=<slug>&g=<group>&b=<button>
    title_slug = (request.query_params.get("title") or "").strip()
    try:
        group_index = max(0, int(request.query_params.get("g") or 0))
    except (TypeError, ValueError):
        group_index = 0
    try:
        button_index = max(0, int(request.query_params.get("b") or 0))
    except (TypeError, ValueError):
        button_index = 0

    watch_groups = []
    title_page = None
    try:
        import re as _re
        raw_page = None
        if title_slug:
            raw_page = await db.catalog_pages.find_one(
                {"slug": title_slug, "published": True}, {"_id": 0}
            )
        if not raw_page and short_code:
            code_re = _re.escape(short_code)
            raw_page = await db.catalog_pages.find_one(
                {"published": True, "groups.buttons.url": {"$regex": code_re, "$options": "i"}},
                {"_id": 0},
            )
            if not raw_page:
                async for cand in db.catalog_pages.find(
                    {"published": True, "groups.0": {"$exists": True}},
                    {"_id": 0, "slug": 1, "groups": 1, "poster_path": 1, "title": 1, "name": 1},
                ).limit(200):
                    groups = cand.get("groups") or []
                    hit = any(
                        short_code in str((b or {}).get("url") or (b or {}).get("link") or "")
                        for g in groups for b in ((g or {}).get("buttons") or [])
                    )
                    if hit:
                        raw_page = cand
                        break
        if raw_page:
            title_page = serialize_catalog_doc(raw_page, cf_base)
            if not title_slug:
                title_slug = str(title_page.get("slug") or "")
            all_groups = title_page.get("groups") or []
            mix_codes_needed: list[str] = []
            for g in all_groups:
                box = str((g or {}).get("box") or "watch").strip().lower()
                if box not in ("watch", ""):
                    continue
                for btn in (g.get("buttons") or []):
                    if not isinstance(btn, dict):
                        continue
                    u = (btn.get("url") or btn.get("link") or "").strip()
                    mm = _re.search(r"/watch/(mix_[A-Za-z0-9_-]+)", u)
                    if mm and mm.group(1) not in mix_codes_needed:
                        mix_codes_needed.append(mm.group(1))
            mix_cache_map: dict[str, dict] = {}
            if mix_codes_needed:
                async for md in db.mixbatches.find({"_id": {"$in": mix_codes_needed}}):
                    mix_cache_map[str(md["_id"])] = md
            merged_groups_to_append: list[dict] = []
            merged_part_num = 0
            for g in all_groups:
                box = str((g or {}).get("box") or "watch").strip().lower()
                if box not in ("watch", ""):
                    continue
                g_name = (g.get("name") or "Watch Group").strip() or "Watch Group"
                buttons = []
                for btn in (g.get("buttons") or []):
                    if not isinstance(btn, dict):
                        continue
                    url = (btn.get("url") or btn.get("link") or "").strip()
                    name = (btn.get("name") or btn.get("text") or "Watch").strip() or "Watch"
                    mm = _re.search(r"/watch/(mix_[A-Za-z0-9_-]+)", url)
                    if mm and mm.group(1) in mix_cache_map:
                        md = mix_cache_map[mm.group(1)]
                        for idx_m, it in enumerate(md.get("items") or [], start=1):
                            merged_part_num += 1
                            p_name = str(it.get("name") or f"Part {idx_m}").strip()
                            sc_m = str(it.get("short_code") or "").strip()
                            if sc_m:
                                merged_groups_to_append.append({
                                    "name": p_name,
                                    "tag": str(merged_part_num),
                                    "merged": True,
                                    "mix_code": mm.group(1),
                                    "buttons": [{"name": p_name, "url": f"/watch/{sc_m}"}],
                                })
                    elif url:
                        buttons.append({"name": name, "url": url})
                if buttons:
                    watch_groups.append({
                        "name": g_name,
                        "buttons": buttons,
                    })
            if merged_groups_to_append:
                if short_code.startswith("mix_"):
                    match_idx = next((i for i, mg in enumerate(merged_groups_to_append) if mg.get("mix_code") == short_code), 0)
                    group_index = len(watch_groups) + match_idx + (group_index if group_index < len(merged_groups_to_append) else 0)
                    button_index = 0
                watch_groups.extend(merged_groups_to_append)
            if group_index >= len(watch_groups):
                group_index = 0
            if watch_groups:
                btns = watch_groups[group_index].get("buttons") or []
                if button_index >= len(btns):
                    button_index = 0
    except Exception as exc:
        logger.warning("watch title context load failed: %s", exc)

    if not watch_groups and short_code.startswith("mix_") and mix_doc:
        mix_items = mix_doc.get("items") or []
        if group_index >= len(mix_items):
            group_index = 0
        button_index = 0
        title_page = {
            "title": str(mix_doc.get("title") or file_data.get("filename") or "Playlist"),
            "slug": "",
            "poster_path": "",
            "backdrop_path": "",
        }
        for idx_m, it in enumerate(mix_items, start=1):
            nm = str(it.get("name") or f"Part {idx_m}").strip()
            sc_m = str(it.get("short_code") or "").strip()
            if sc_m:
                watch_groups.append({
                    "name": nm,
                    "tag": str(idx_m),
                    "merged": True,
                    "mix_code": short_code,
                    "buttons": [{"name": nm, "url": f"/watch/{sc_m}"}],
                })

    fs_user = (player_settings.get("filestore_bot_username") or "").strip().lstrip("@")

    # Instant-play prewarm: fetch first 6 MiB + last 2 MiB into RAM while browser downloads watch.html & movi-player JS
    try:
        if file_data and player_settings.get("streaming_enabled", True) and player_settings.get("built_in_player_enabled", True):
            _hls_sc = str(file_data.get("short_code") or short_code)
            _is_ext_file = _hls_sc.startswith("ext_") or bool(file_data.get("external_url") and not (file_data.get("chat_id") or file_data.get("storage_chat_id")))
            if not _is_ext_file:
                from app.streamer.engine import prewarm_stream_head
                _pw_clients = session_manager.get_all_clients()
                if _pw_clients or session_manager.bot_client:
                    asyncio.create_task(
                        prewarm_stream_head(
                            clients=_pw_clients,
                            chat_id=int(file_data.get("chat_id") or 0),
                            message_id=int(file_data.get("message_id") or 0),
                            file_size=int(file_data.get("file_size") or 0),
                            file_id=file_data.get("file_id"),
                            storage_chat_id=file_data.get("storage_chat_id"),
                            storage_message_id=file_data.get("storage_message_id"),
                            bot_client=session_manager.bot_client,
                            short_code=_hls_sc,
                        )
                    )
            # Prewarm HLS seg_0 (2s fast-start) + progressive lookahead for BOTH Telegram and external watch URLs!
            from app.streamer.hls import get_or_build_hls_segment, get_cached_hls_duration, set_cached_hls_duration
            _hls_dur = get_cached_hls_duration(_hls_sc) or float(((file_data.get("tracks_info") or {}).get("duration") if isinstance(file_data.get("tracks_info"), dict) else 0) or file_data.get("duration") or 0.0)
            if _hls_dur > 0.5:
                set_cached_hls_duration(_hls_sc, _hls_dur)
            else:
                _est_sz = int(file_data.get("file_size") or 0)
                _hls_dur = max(60.0, min(14400.0, _est_sz / 250000.0)) if _est_sz > 0 else 1800.0
            asyncio.create_task(
                get_or_build_hls_segment(
                    short_code=_hls_sc,
                    audio_idx=0,
                    seg_idx=0,
                    total_duration=_hls_dur,
                    src_url=f"{_get_local_loopback_origin(request)}/stream/{_hls_sc}",
                    fdoc=file_data,
                    force_v=0,
                    prewarm_next=True,
                    is_background=False,
                )
            )
    except Exception:
        pass

    return templates.TemplateResponse(
        request=request,
        name="watch.html",
        context={
            "request": request,
            "file": file_data,
            "base_url": cf_base,
            "stream_base_url": cf_base,
            "cdn_base_url": __import__("app.streamer.security", fromlist=["get_cdn_base_url"]).get_cdn_base_url(),
            "player_settings": player_settings,
            "title_slug": title_slug or "",
            "title_page": title_page,
            "watch_groups": watch_groups,
            "group_index": group_index,
            "button_index": button_index,
            "filestore_bot_username": fs_user,
            "is_external_media": bool(file_data.get("external_url") and not (file_data.get("chat_id") or file_data.get("storage_chat_id"))),
            "external_direct_fallback": (str(file_data.get("external_url") or "") if (file_data.get("external_url") and file_data.get("source_type") != "gofile") else ""),
            "tracks_info": (file_data.get("tracks_info") if isinstance(file_data.get("tracks_info"), dict) else {}),
        },
    )


@app.post("/api/views/{short_code}")
async def register_view(short_code: str, request: Request):
    """Count one playback view per browser token per file; retries are idempotent."""
    payload = await request.json()
    token = str(payload.get("visitor_token") or "").strip()
    if len(token) < 20 or len(token) > 128:
        raise HTTPException(status_code=400, detail="Invalid visitor token")
    file_data = await files_col.find_one({"short_code": short_code}, {"_id": 1, "access_count": 1})
    if not file_data:
        raise HTTPException(status_code=404, detail="File not found")
    views_col = db.playback_views
    try:
        # Index created at startup in create_indexes()
        await views_col.insert_one({"short_code": short_code, "visitor_token": token, "created_at": datetime.utcnow()})
        await files_col.update_one({"short_code": short_code}, {"$inc": {"access_count": 1}})
    except Exception as exc:
        # Duplicate token means this browser already counted this file. Other DB errors
        # are logged but do not interrupt playback.
        if exc.__class__.__name__ not in ("DuplicateKeyError",):
            logger.warning("View registration failed for %s: %s", short_code, exc)
    latest = await files_col.find_one({"short_code": short_code}, {"access_count": 1})
    return {"views": int((latest or {}).get("access_count") or 0)}


_FILE_META_CACHE: dict[str, tuple[dict, float]] = {}
_REMUX_SEM = asyncio.Semaphore(4)
_TRACKS_CACHE: dict[str, tuple[float, dict]] = {}
_TRACKS_CACHE_TTL = 600.0


async def _get_file_cached(short_code: str):
    import time as _t
    now = _t.monotonic()
    hit = _FILE_META_CACHE.get(short_code)
    if hit and (now - hit[1]) < 120.0:
        return hit[0]
    doc = await files_col.find_one({"short_code": short_code})
    if doc:
        if len(_FILE_META_CACHE) > 20000:
            for k in list(_FILE_META_CACHE.keys())[:1500]:
                _FILE_META_CACHE.pop(k, None)
        _FILE_META_CACHE[short_code] = (doc, now)
    return doc


@app.api_route("/dl/{short_code}", methods=["GET", "HEAD", "OPTIONS"])
@app.api_route("/dl/{short_code}/{extra_name:path}", methods=["GET", "HEAD", "OPTIONS"])
@app.api_route("/stream/{short_code}", methods=["GET", "HEAD", "OPTIONS"])
@app.api_route("/stream/{short_code}/{extra_name:path}", methods=["GET", "HEAD", "OPTIONS"])

async def stream_file(request: Request, short_code: str, extra_name: str = ""):
    """
    Public download (/dl/) and stream (/stream/) endpoint for any user in Chrome, 1DM, ADM, IDM, or players.
    Supports both GET and HEAD requests and RFC 7233 Byte Ranges.
    """
    if request.method == "OPTIONS":
        from starlette.responses import Response as _OptResp
        return _OptResp(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
                "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type",
                "Access-Control-Max-Age": "86400",
            },
        )
    runtime = await get_settings()
    if request.url.path.startswith("/dl/") and runtime.get("downloads_enabled") is False:
        fs = (runtime.get("filestore_bot_username") or "").strip().lstrip("@")
        if fs:
            from fastapi.responses import RedirectResponse
            return RedirectResponse(
                url=f"https://t.me/{fs}?start=file_{short_code}",
                status_code=302,
            )
        raise HTTPException(status_code=403, detail="Downloads are currently disabled")
    if request.url.path.startswith("/stream/") and runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")

    short_code = validate_short_code(short_code)
    file_data = await _get_file_cached(short_code)
    if not file_data:
        raise HTTPException(status_code=404, detail="File not found")
    # Track real stream/download request counts for /traffic
    _ip = get_client_ip(request)
    _vh = hash_visitor_id(_ip, request.headers.get("user-agent") or "", datetime.utcnow().strftime("%Y-%m-%d"))
    if request.url.path.startswith("/dl/"):
        record_download_request(_vh, bytes_sent=0)
    elif request.url.path.startswith("/stream/"):
        record_stream_request(_vh, bytes_sent=0)
    ext_url = file_data.get("external_url")
    if ext_url:
        ext_url = validate_external_media_url(ext_url, allow_private=True)
    if ext_url:
        import mimetypes as _mt
        import httpx as _httpx
        from urllib.parse import urlparse as _ext_up
        from starlette.responses import StreamingResponse, Response as _StarResp
        from starlette.background import BackgroundTask

        # Reuse a shared keep-alive AsyncClient (clearing cookies to prevent cross-host contamination)
        _proxy_client = globals().get("_EXT_PROXY_HTTPX_CLIENT")
        if _proxy_client is None or getattr(_proxy_client, "is_closed", True):
            _proxy_client = _httpx.AsyncClient(
                follow_redirects=True,
                http2=False,
                limits=_httpx.Limits(max_connections=200, max_keepalive_connections=60, keepalive_expiry=60.0),
                timeout=_httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0),
            )
            globals()["_EXT_PROXY_HTTPX_CLIENT"] = _proxy_client
        try:
            _proxy_client.cookies.clear()
        except Exception:
            pass

        _browser_ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )

        def _build_ext_headers(fdoc: dict, range_hdr: str | None) -> dict[str, str]:
            hdrs = {"User-Agent": _browser_ua, "Accept": "*/*", "Accept-Encoding": "identity"}
            eh = fdoc.get("external_headers")
            if isinstance(eh, dict):
                for _hk, _hv in eh.items():
                    if _hk and _hv:
                        hdrs[str(_hk)] = str(_hv)
            if range_hdr:
                hdrs["Range"] = range_hdr
            return hdrs

        req_range = request.headers.get("range")
        is_dl_path = request.url.path.startswith("/dl/")
        req_headers = _build_ext_headers(file_data, req_range)
        _temp_client = None

        async def _open_upstream(method: str, target_url: str, hdrs: dict[str, str], *, fresh_client: bool = False):
            nonlocal _temp_client
            if fresh_client:
                if _temp_client is not None:
                    try:
                        await _temp_client.aclose()
                    except Exception:
                        pass
                _temp_client = _httpx.AsyncClient(
                    follow_redirects=True,
                    http2=False,
                    timeout=_httpx.Timeout(connect=20.0, read=120.0, write=30.0, pool=20.0),
                )
                _r = _temp_client.build_request(method, target_url, headers=hdrs)
                return await _temp_client.send(_r, stream=True)
            _r = _proxy_client.build_request(method, target_url, headers=hdrs)
            return await _proxy_client.send(_r, stream=True)

        _resp = None
        _used_head_range_probe = False
        try:
            # 0. If direct *.gofile.io link lacks accountToken cookie, attach one proactively
            _init_host = (_ext_up(ext_url).hostname or "").lower()
            if (_init_host == "gofile.io" or _init_host.endswith(".gofile.io")) and "Cookie" not in req_headers and "cookie" not in req_headers:
                try:
                    from app.utils.gofile import get_gofile_download_headers as _gf_dl_hdrs
                    _gf_h = await _gf_dl_hdrs(db=db)
                    if _gf_h.get("Cookie"):
                        req_headers.update(_gf_h)
                except Exception:
                    pass

            _resp = await _open_upstream(request.method, ext_url, req_headers)

            # 0. If upstream rate-limits (HTTP 429), back off briefly and retry once
            if _resp.status_code == 429:
                _ra_hdr = str(_resp.headers.get("retry-after") or "").strip()
                try:
                    _ra_wait = min(max(float(_ra_hdr), 0.5), 2.0)
                except Exception:
                    _ra_wait = 0.8
                await _resp.aclose()
                await asyncio.sleep(_ra_wait)
                _resp = await _open_upstream(request.method, ext_url, req_headers)

            # 1. If HEAD is rejected by upstream, probe with 1-byte GET Range
            if request.method == "HEAD" and _resp.status_code in (400, 401, 403, 405, 501):
                await _resp.aclose()
                _used_head_range_probe = True
                _resp = await _open_upstream("GET", ext_url, {**req_headers, "Range": "bytes=0-0"})

            _active_method = "GET" if _used_head_range_probe else request.method
            _active_hdrs = ({**req_headers, "Range": "bytes=0-0"} if _used_head_range_probe else dict(req_headers))

            # 2A. Retry with Referer/Origin for hotlink-protected non-GoFile hosts
            if _resp.status_code in (401, 403, 406) and file_data.get("source_type") != "gofile":
                _ep = _ext_up(ext_url)
                if _ep.scheme and _ep.netloc:
                    await _resp.aclose()
                    _orig = f"{_ep.scheme}://{_ep.netloc}"
                    _ref_hdrs = {
                        **_active_hdrs,
                        "Referer": _orig + "/",
                        "Origin": _orig,
                        "Sec-Fetch-Dest": "video",
                        "Sec-Fetch-Mode": "no-cors",
                    }
                    _resp = await _open_upstream(_active_method, ext_url, _ref_hdrs)

            # 2B. Retry with clean media-player UA (Lavf) — bypasses WAFs rejecting fake Chrome UAs
            if _resp.status_code in (401, 403, 406) and file_data.get("source_type") != "gofile":
                await _resp.aclose()
                _lavf_hdrs = {"User-Agent": "Lavf/60.16.100", "Accept": "*/*", "Accept-Encoding": "identity"}
                if isinstance(file_data.get("external_headers"), dict):
                    for _hk, _hv in file_data["external_headers"].items():
                        if _hk and _hv and str(_hk).lower() != "user-agent":
                            _lavf_hdrs[str(_hk)] = str(_hv)
                if _active_hdrs.get("Range"):
                    _lavf_hdrs["Range"] = _active_hdrs["Range"]
                _resp = await _open_upstream(_active_method, ext_url, _lavf_hdrs)

            # 2C. Retry with a fresh per-request cookie jar (for redirect chains that set session cookies)
            _resp_ct_low = str(_resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if (_resp.status_code in (401, 403, 406) or _resp_ct_low.startswith("text/html")) and file_data.get("source_type") != "gofile":
                await _resp.aclose()
                _resp = await _open_upstream(_active_method, ext_url, _active_hdrs, fresh_client=True)
                _resp_ct_low = str(_resp.headers.get("content-type") or "").split(";")[0].strip().lower()

            # 3. Check if admin recently replaced the link in MongoDB (bypass stale 120s _FILE_META_CACHE)
            if _resp.status_code >= 400 or _resp_ct_low.startswith("text/html"):
                _fresh_doc = await files_col.find_one({"short_code": short_code})
                if _fresh_doc and _fresh_doc.get("external_url") and _fresh_doc.get("external_url") != ext_url:
                    await _resp.aclose()
                    file_data = _fresh_doc
                    _FILE_META_CACHE[short_code] = (file_data, time.monotonic())
                    ext_url = validate_external_media_url(str(file_data["external_url"]), allow_private=True)
                    req_headers = _build_ext_headers(file_data, req_range)
                    _used_head_range_probe = False
                    _resp = await _open_upstream(request.method, ext_url, req_headers)
                    _resp_ct_low = str(_resp.headers.get("content-type") or "").split(";")[0].strip().lower()

            # 4. Instant anytime GoFile refresh (share URL or direct *.gofile.io token refresh)
            _cur_host = (_ext_up(ext_url).hostname or "").lower()
            _is_gf_host = (_cur_host == "gofile.io" or _cur_host.endswith(".gofile.io"))
            if _resp.status_code in (401, 403, 404, 410) or _resp_ct_low.startswith("text/html"):
                if file_data.get("source_type") == "gofile" and file_data.get("gofile_share_url"):
                    await _resp.aclose()
                    from app.utils.gofile import refresh_gofile_file_doc
                    file_data, _gf_ref = await refresh_gofile_file_doc(file_data, db=db, files_col=files_col, force=True)
                    if _gf_ref and file_data.get("external_url"):
                        _FILE_META_CACHE[short_code] = (file_data, time.monotonic())
                        ext_url = validate_external_media_url(str(file_data["external_url"]), allow_private=True)
                        req_headers = _build_ext_headers(file_data, req_range)
                        _used_head_range_probe = False
                        _resp = await _open_upstream(request.method, ext_url, req_headers)
                        _resp_ct_low = str(_resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                elif _is_gf_host:
                    await _resp.aclose()
                    from app.utils.gofile import get_gofile_download_headers as _gf_dl_hdrs
                    _gf_h = await _gf_dl_hdrs(db=db, force_new_guest=True)
                    if _gf_h.get("Cookie"):
                        req_headers.update(_gf_h)
                        _resp = await _open_upstream(_active_method, ext_url, req_headers)
                        _resp_ct_low = str(_resp.headers.get("content-type") or "").split(";")[0].strip().lower()

            # 5. Retry without Range on HTTP 416
            if _resp.status_code == 416 and "Range" in req_headers:
                await _resp.aclose()
                req_headers.pop("Range", None)
                _resp = await _open_upstream(request.method, ext_url, req_headers)
                _resp_ct_low = str(_resp.headers.get("content-type") or "").split(";")[0].strip().lower()

            # 6. Handle final upstream failure without triggering Movi Player 401/403 "Access Expired"
            if _resp.status_code >= 400 or _resp_ct_low.startswith("text/html"):
                _bad_status = _resp.status_code
                await _resp.aclose()
                if _temp_client is not None:
                    try:
                        await _temp_client.aclose()
                    except Exception:
                        pass
                logger.warning("external stream failed %s upstream=%s status=%s ct=%s", short_code, ext_url[:90], _bad_status, _resp_ct_low)
                # If upstream rate-limits server IP (HTTP 429), redirect browser/player directly to ext_url so user IP streams cleanly
                if _bad_status == 429 and file_data.get("source_type") != "gofile":
                    from fastapi.responses import RedirectResponse as _ExtRedir
                    return _ExtRedir(url=ext_url, status_code=302, headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})
                # Only redirect on /dl/ browser download for 401/403/406; NEVER 302 /stream/ to a 401/403 upstream (causes Movi Player "Access Expired")
                if is_dl_path and (_bad_status in (401, 403, 406) or _resp_ct_low.startswith("text/html")) and file_data.get("source_type") != "gofile":
                    from fastapi.responses import RedirectResponse as _ExtRedir
                    return _ExtRedir(url=ext_url, status_code=302, headers={"Cache-Control": "no-store"})
                raise HTTPException(
                    status_code=503,
                    detail=f"Upstream media temporarily unavailable (HTTP {_bad_status})",
                    headers={
                        "Cache-Control": "no-store",
                        "Retry-After": "2",
                        "Access-Control-Allow-Origin": "*",
                        "X-Stream-Upstream-Status": str(_bad_status),
                    },
                )

            # 7. Build clean media headers for Movi Player & downloads
            resp_headers: dict[str, str] = {}
            for _h in ("content-type", "content-length", "content-range", "accept-ranges"):
                if _resp.headers.get(_h):
                    resp_headers[_h] = _resp.headers[_h]
            if "accept-ranges" not in resp_headers:
                resp_headers["accept-ranges"] = "bytes"
            resp_headers["Access-Control-Allow-Origin"] = "*"
            resp_headers["Access-Control-Expose-Headers"] = "Content-Length, Content-Range, Accept-Ranges, Content-Type"
            resp_headers["Cache-Control"] = "public, max-age=86400, s-maxage=86400, no-transform"
            resp_headers["CDN-Cache-Control"] = "public, max-age=86400"
            resp_headers["Cloudflare-CDN-Cache-Control"] = "public, max-age=86400"
            resp_headers["Content-Encoding"] = "identity"
            resp_headers["X-Accel-Buffering"] = "no"
            resp_headers["Vary"] = "Range"
            resp_headers["Connection"] = "keep-alive"
            resp_headers["Keep-Alive"] = "timeout=120, max=1000"

            _fname = str(file_data.get("filename") or "video.mp4")
            _inferred_ct = _mt.guess_type(_fname)[0] or file_data.get("mime_type") or "video/mp4"
            if _fname.lower().endswith(".mkv"):
                _inferred_ct = "video/x-matroska"
            _raw_ct = str(resp_headers.get("content-type") or "").split(";")[0].strip().lower()
            if not _raw_ct or _raw_ct == "application/octet-stream":
                _media_type = _inferred_ct
                resp_headers["content-type"] = _media_type
            else:
                _media_type = _raw_ct

            # Never send Content-Disposition: attachment on /stream/ (breaks inline player)
            if is_dl_path:
                if _resp.headers.get("content-disposition"):
                    resp_headers["content-disposition"] = _resp.headers["content-disposition"]
                else:
                    from urllib.parse import quote as _q
                    resp_headers["content-disposition"] = f"attachment; filename*=UTF-8''{_q(_fname)}"
            else:
                resp_headers["content-disposition"] = "inline"

            if request.method == "HEAD":
                # Fix HEAD fallback: if we probed with GET Range: bytes=0-0, restore total Content-Length and 200 OK
                _out_status = _resp.status_code
                if _used_head_range_probe or _out_status == 206:
                    _cr = resp_headers.pop("content-range", "")
                    _tot_m = re.search(r"/(\d+)$", _cr)
                    if _tot_m:
                        resp_headers["content-length"] = _tot_m.group(1)
                    elif int(file_data.get("file_size") or 0) > 0:
                        resp_headers["content-length"] = str(int(file_data["file_size"]))
                    _out_status = 200
                await _resp.aclose()
                return _StarResp(status_code=_out_status, headers=resp_headers, media_type=_media_type)

            async def _cleanup():
                try:
                    await _resp.aclose()
                except Exception:
                    pass
                if _temp_client is not None:
                    try:
                        await _temp_client.aclose()
                    except Exception:
                        pass

            # If client sent a Range request but upstream ignored it and returned 200 OK,
            # synthesize an exact RFC 7233 206 Partial Content slice so Movi Player never retries/stalls.
            _req_range = (request.headers.get("range") or request.headers.get("Range") or "").strip()
            if _req_range and _resp.status_code == 200 and not is_dl_path:
                _rm = re.search(r"bytes=(\d+)-(\d*)", _req_range, flags=re.I)
                _tot_len = int(resp_headers.get("content-length") or file_data.get("file_size") or 0)
                if _rm and _tot_len > 0:
                    _r_start = int(_rm.group(1))
                    _r_end = int(_rm.group(2)) if _rm.group(2) else (_tot_len - 1)
                    _r_end = min(_r_end, _tot_len - 1)
                    if 0 <= _r_start <= _r_end and _r_start <= 16 * 1024 * 1024:
                        resp_headers["content-range"] = f"bytes {_r_start}-{_r_end}/{_tot_len}"
                        resp_headers["content-length"] = str(_r_end - _r_start + 1)

                        async def _slice_206(_r=_resp, _s=_r_start, _e=_r_end):
                            pos = 0
                            async for chunk in _r.aiter_bytes(chunk_size=524288):
                                if not chunk:
                                    continue
                                c_end = pos + len(chunk) - 1
                                if c_end >= _s and pos <= _e:
                                    lo = max(0, _s - pos)
                                    hi = min(len(chunk), _e - pos + 1)
                                    if hi > lo:
                                        yield chunk[lo:hi]
                                pos += len(chunk)
                                if pos > _e:
                                    break

                        return StreamingResponse(
                            _slice_206(),
                            status_code=206,
                            headers=resp_headers,
                            media_type=_media_type,
                            background=BackgroundTask(_cleanup),
                        )

            return StreamingResponse(
                _resp.aiter_bytes(chunk_size=524288),
                status_code=_resp.status_code,
                headers=resp_headers,
                media_type=_media_type,
                background=BackgroundTask(_cleanup),
            )
        except HTTPException:
            raise
        except Exception as _exc:
            if _resp is not None:
                try:
                    await _resp.aclose()
                except Exception:
                    pass
            logger.warning("external stream exception %s upstream=%s err=%s: %s", short_code, ext_url[:90], type(_exc).__name__, _exc)
            raise HTTPException(
                status_code=503,
                detail=f"Temporary upstream error ({type(_exc).__name__})",
                headers={"Cache-Control": "no-store", "Retry-After": "2"},
            ) from _exc

    # Views are counted only when playback starts via /api/views/{short_code}.
    # Stream, HEAD and byte-range requests are intentionally not counted.

    all_clients = session_manager.get_all_clients()
    if not all_clients and session_manager.bot_client is None:
        raise HTTPException(status_code=503, detail="Telegram sessions are unavailable")

    try:
        return await get_streaming_response(
            clients=all_clients,
            chat_id=file_data.get("chat_id"),
            message_id=file_data.get("message_id"),
            file_size=int(file_data.get("file_size") or 0),
            filename=file_data.get("filename") or extra_name or "media",
            mime_type=file_data.get("mime_type") or "application/octet-stream",
            request=request,
            chunk_size=settings.STREAM_CHUNK_SIZE,
            file_id=file_data.get("file_id"),
            storage_chat_id=file_data.get("storage_chat_id"),
            storage_message_id=file_data.get("storage_message_id"),
            bot_client=session_manager.bot_client,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Download/stream setup failed for short_code=%s path=%s", short_code, request.url.path)
        raise HTTPException(status_code=503, detail="Telegram media is temporarily unavailable. Please retry shortly.") from exc




@app.api_route("/api/prewarm/{short_code}", methods=["GET", "POST"])
async def prewarm_stream_endpoint(short_code: str, request: Request):
    """Non-blocking OTT prewarm for first chunks + HLS fast-start seg_0."""
    file_data = await _get_file_cached(short_code)
    if not file_data:
        return JSONResponse({"ok": False}, status_code=404)
    _is_ext = bool(file_data.get("external_url") and not (file_data.get("chat_id") or file_data.get("storage_chat_id")))
    try:
        if not _is_ext:
            from app.streamer.engine import prewarm_stream_head
            _pw_clients = session_manager.get_all_clients()
            if _pw_clients or session_manager.bot_client:
                asyncio.create_task(
                    prewarm_stream_head(
                        clients=_pw_clients,
                        chat_id=file_data.get("chat_id"),
                        message_id=file_data.get("message_id"),
                        file_size=int(file_data.get("file_size") or 0),
                        file_id=file_data.get("file_id"),
                        storage_chat_id=file_data.get("storage_chat_id"),
                        storage_message_id=file_data.get("storage_message_id"),
                        bot_client=session_manager.bot_client,
                        short_code=short_code,
                    )
                )
        from app.streamer.hls import get_or_build_hls_segment, get_cached_hls_duration
        _tinfo = file_data.get("tracks_info") if isinstance(file_data.get("tracks_info"), dict) else {}
        _dur_pw = get_cached_hls_duration(short_code) or float(_tinfo.get("duration") or file_data.get("duration") or 0.0)
        if _dur_pw <= 0.5:
            _fsz = int(file_data.get("file_size") or 0)
            _dur_pw = max(60.0, min(14400.0, _fsz / 250000.0)) if _fsz > 0 else 1800.0
        asyncio.create_task(
            get_or_build_hls_segment(
                short_code=short_code,
                audio_idx=0,
                seg_idx=0,
                total_duration=_dur_pw,
                src_url=f"{_get_local_loopback_origin(request)}/stream/{short_code}",
                fdoc=file_data,
                force_v=0,
                prewarm_next=True,
                is_background=True,
            )
        )
    except Exception:
        pass
    return JSONResponse({"ok": True, "prewarming": True, "external": _is_ext}, headers={"Cache-Control": "no-store"})


@app.get("/api/tracks/{short_code}")
async def get_tracks(short_code: str, request: Request):
    """Return available audio/video/subtitle tracks for a media file."""
    now = time.monotonic()
    mem_cached = _TRACKS_CACHE.get(short_code)
    if mem_cached and (now - mem_cached[0]) < _TRACKS_CACHE_TTL:
        return JSONResponse(mem_cached[1], headers={"Cache-Control": "public, max-age=86400, s-maxage=86400", "CDN-Cache-Control": "public, max-age=86400", "Cloudflare-CDN-Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})
    file_data = await _get_file_cached(short_code)
    if not file_data:
        raise HTTPException(status_code=404, detail="File not found")

    cached = file_data.get('tracks_info')
    if cached and not cached.get('error') and int(cached.get('probe_version') or 0) >= 4 and float(cached.get('duration') or 0) > 0:
        if len(_TRACKS_CACHE) > 5000:
            _TRACKS_CACHE.clear()
        _TRACKS_CACHE[short_code] = (now, cached)
        return JSONResponse(cached, headers={"Cache-Control": "public, max-age=86400, s-maxage=86400", "CDN-Cache-Control": "public, max-age=86400", "Cloudflare-CDN-Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})

    if file_data.get("external_url") and not (file_data.get("chat_id") or file_data.get("storage_chat_id")):
        from app.streamer.probe import probe_tracks_from_url
        _ext_probe_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"
        _probed = await probe_tracks_from_url(_ext_probe_url, fallback_duration=float(file_data.get("duration") or 0.0))
        if _probed and not _probed.get("error"):
            _probed["external"] = True
            _dur_p = float(_probed.get("duration") or 0.0)
            try:
                await files_col.update_one(
                    {"short_code": short_code},
                    {"$set": {"tracks_info": _probed, **({"duration": _dur_p} if _dur_p > 0.5 else {})}},
                )
            except Exception:
                pass
            if len(_TRACKS_CACHE) > 5000:
                _TRACKS_CACHE.clear()
            _TRACKS_CACHE[short_code] = (now, _probed)
            return JSONResponse(_probed, headers={"Cache-Control": "public, max-age=86400, s-maxage=86400", "CDN-Cache-Control": "public, max-age=86400", "Cloudflare-CDN-Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})
        return JSONResponse({
            "video_tracks": [],
            "audio_tracks": [],
            "subtitle_tracks": [],
            "has_multiple_audio": False,
            "external": True,
        })

    client = session_manager.bot_client or session_manager.get_client()
    if not client:
        raise HTTPException(status_code=503, detail="Telegram session unavailable")

    try:
        # Prefer original source message; storage channel is optional
        chat_id = file_data.get("chat_id") or file_data.get("storage_chat_id")
        msg_id = file_data.get("message_id") or file_data.get("storage_message_id")
        msg = await client.get_messages(chat_id, msg_id)
        if isinstance(msg, list):
            msg = msg[0] if msg else None
        if (not msg or getattr(msg, "empty", False)) and file_data.get("storage_chat_id") and file_data.get("storage_chat_id") != chat_id:
            msg = await client.get_messages(file_data["storage_chat_id"], file_data.get("storage_message_id"))
            if isinstance(msg, list):
                msg = msg[0] if msg else None
        if not msg or getattr(msg, "empty", False):
            raise HTTPException(status_code=404, detail="Media no longer available (bot needs access to the source chat)")

        if msg.photo and not (msg.document or msg.video or msg.audio):
            return JSONResponse({
                "video_tracks": [],
                "audio_tracks": [],
                "subtitle_tracks": [],
                "has_multiple_audio": False
            })

        _probe_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"
        tracks_info = await probe_tracks(client, msg, file_data['file_size'], local_stream_url=_probe_url)

        if not tracks_info.get('error'):
            if len(_TRACKS_CACHE) > 5000:
                _TRACKS_CACHE.clear()
            _TRACKS_CACHE[short_code] = (now, tracks_info)
            await files_col.update_one(
                {"short_code": short_code},
                {"$set": {"tracks_info": tracks_info, "duration": float(tracks_info.get("duration") or 0.0)}}
            )
            try:
                from app.utils.autoupdate import backfill_pages_for_short_code
                asyncio.create_task(backfill_pages_for_short_code(short_code, tracks_info, str(file_data.get("filename") or "")))
            except Exception:
                pass

        return JSONResponse(tracks_info, headers={"Cache-Control": "public, max-age=86400, s-maxage=86400", "CDN-Cache-Control": "public, max-age=86400", "Cloudflare-CDN-Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Track probing error: {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="Failed to probe tracks")


@app.api_route("/audio-aac/{short_code}", methods=["GET", "HEAD"])
async def audio_aac_file(request: Request, short_code: str, audio: int = 0, ss: float = 0.0):
    """Lightweight universal streaming audio companion for Movi Player MP3/legacy tracks."""
    if (await get_settings()).get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    file_data = await _get_file_cached(short_code)
    if not file_data:
        raise HTTPException(status_code=404, detail="File not found")
    if audio < 0 or audio > 32:
        raise HTTPException(status_code=400, detail="Invalid audio track")
    if request.method.upper() == "HEAD":
        return Response(
            status_code=200,
            media_type="audio/mpeg",
            headers={
                "Content-Type": "audio/mpeg",
                "Accept-Ranges": "none",
                "Cache-Control": "no-store, no-transform",
                "X-Accel-Buffering": "no",
                "Access-Control-Allow-Origin": "*",
            },
        )
    _srv = request.scope.get("server") or ()
    _port = int(_srv[1]) if (len(_srv) >= 2 and _srv[1]) else int(os.environ.get("PORT", "8000") or 8000)
    local_url = f"http://127.0.0.1:{_port}/stream/{short_code}"
    return await get_audio_aac_response(
        local_stream_url=local_url,
        audio_track=audio,
        start_time=max(0.0, float(ss or 0.0)),
    )


@app.api_route("/remux/{short_code}", methods=["GET", "HEAD"])
async def remux_file(request: Request, short_code: str, audio: int = 0, aac: int = 1, ss: float = 0.0):
    """Browser-friendly fragmented MP4; AAC by default for universal audio."""
    if (await get_settings()).get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    file_data = await _get_file_cached(short_code)
    if not file_data:
        raise HTTPException(status_code=404, detail="File not found")
    if audio < 0 or audio > 32:
        raise HTTPException(status_code=400, detail="Invalid audio track")
    is_ext_media = bool(file_data.get("external_url") and not (file_data.get("chat_id") or file_data.get("storage_chat_id")))
    clients = session_manager.get_all_clients()
    if not is_ext_media and not clients and session_manager.bot_client is None:
        raise HTTPException(status_code=503, detail="Telegram sessions are unavailable")
    if request.method.upper() == "HEAD":
        return Response(
            status_code=200,
            media_type="video/mp4",
            headers={
                "Content-Type": "video/mp4",
                "Accept-Ranges": "none",
                "Cache-Control": "no-store, no-transform",
                "X-Accel-Buffering": "no",
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Expose-Headers": "Content-Type, Content-Disposition",
            },
        )
    try:
        async with _REMUX_SEM:
            return await get_remux_response(
                clients=clients,
                chat_id=int(file_data.get("chat_id") or 0),
                message_id=int(file_data.get("message_id") or 0),
                file_size=int(file_data.get("file_size") or 0),
                filename=file_data.get("filename") or "media.mp4",
                audio_track=audio,
                force_aac=bool(aac),
                start_time=max(0.0, float(ss or 0.0)),
                local_stream_url=f"{_get_local_loopback_origin(request)}/stream/{short_code}",
                file_id=file_data.get("file_id"),
                storage_chat_id=file_data.get("storage_chat_id"),
                storage_message_id=file_data.get("storage_message_id"),
                bot_client=session_manager.bot_client,
                force_http_input=is_ext_media,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Remux error: %s", e)
        raise HTTPException(status_code=500, detail="Error starting remux stream")


@app.api_route("/subtitle/{short_code}", methods=["GET", "HEAD"])
async def subtitle_file(request: Request, short_code: str, track: int = 0):
    """Extract embedded subtitle track as WebVTT for custom-player."""
    if (await get_settings()).get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    file_data = await _get_file_cached(short_code)
    if not file_data:
        raise HTTPException(status_code=404, detail="File not found")
    if track < 0 or track > 64:
        raise HTTPException(status_code=400, detail="Invalid subtitle track")
    clients = session_manager.get_all_clients()
    if not clients and session_manager.bot_client is None:
        raise HTTPException(status_code=503, detail="Telegram sessions are unavailable")
    try:
        return await get_subtitle_response(
            clients=clients,
            chat_id=file_data["chat_id"],
            message_id=file_data["message_id"],
            file_size=int(file_data.get("file_size") or 0),
            sub_track=track,
            file_id=file_data.get("file_id"),
            storage_chat_id=file_data.get("storage_chat_id"),
            storage_message_id=file_data.get("storage_message_id"),
            bot_client=session_manager.bot_client,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Subtitle extract error: %s", e)
        raise HTTPException(status_code=500, detail="Error extracting subtitle")


@app.api_route("/_tgstream/{chat_id}/{message_id}", methods=["GET", "HEAD"])
async def internal_tg_stream(request: Request, chat_id: int, message_id: int):
    """Local-only stream of a Telegram message media for mediainfo/ffmpeg (Range supported)."""
    if not is_loopback_or_internal(request):
        raise HTTPException(status_code=403, detail="Forbidden: internal endpoint")
    clients = session_manager.get_all_clients()
    if not clients and session_manager.bot_client is None:
        raise HTTPException(status_code=503, detail="No Telegram sessions")
    client = session_manager.bot_client or clients[0]
    try:
        msg = await client.get_messages(chat_id, message_id)
        if isinstance(msg, list):
            msg = msg[0] if msg else None
        if not msg:
            raise HTTPException(status_code=404, detail="Message not found")
        media = msg.video or msg.document or msg.audio or msg.animation or msg.voice or msg.video_note
        if not media and not msg.photo:
            raise HTTPException(status_code=404, detail="No media")
        if msg.photo and not media:
            photo = msg.photo[-1] if isinstance(msg.photo, (list, tuple)) else msg.photo
            file_size = getattr(photo, "file_size", 0) or 0
            filename = f"photo_{message_id}.jpg"
            mime = "image/jpeg"
            fid = getattr(photo, "file_id", None)
        else:
            file_size = getattr(media, "file_size", None) or 0
            filename = getattr(media, "file_name", None) or f"file_{message_id}"
            mime = getattr(media, "mime_type", None) or "application/octet-stream"
            fid = getattr(media, "file_id", None)
        if file_size <= 0:
            raise HTTPException(status_code=422, detail="Unknown file size")
        return await get_streaming_response(
            clients=clients,
            chat_id=chat_id,
            message_id=message_id,
            file_size=file_size,
            filename=filename,
            mime_type=mime,
            request=request,
            chunk_size=settings.STREAM_CHUNK_SIZE,
            file_id=fid,
            bot_client=session_manager.bot_client,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("internal_tg_stream")
        raise HTTPException(status_code=500, detail=str(e))



# ── Server-Side Download Endpoints ───────────────────────────────────────







# ---------------- Smart TV Pairing Endpoints ---------------- #
import random as _tv_random
import time as _tv_time

_TV_PAIR_CODES: dict = {}
_TV_CODE_TTL_SEC = 600  # 10 minutes


def _tv_prune_codes() -> None:
    now = _tv_time.time()
    expired = [k for k, v in _TV_PAIR_CODES.items() if float(v.get("expires_at", 0)) <= now]
    for k in expired:
        _TV_PAIR_CODES.pop(k, None)


def _tv_make_unique_code() -> str:
    _tv_prune_codes()
    for _ in range(50):
        code = f"{_tv_random.randint(1000, 9999)}"
        if code not in _TV_PAIR_CODES:
            return code
    return f"{int(_tv_time.time() * 1000) % 9000 + 1000}"




# === Dual Player Backend: Signed Stream Tokens, CDN Headers, WebVTT Subtitles & Main Player Fast Audio Remux ===
@app.get("/api/stream-token/{short_code}")
async def api_stream_token(short_code: str, request: Request):
    from app.streamer.security import sign_stream_token, get_cdn_base_url, get_drm_config, cdn_headers
    exp, sig = sign_stream_token(short_code, ttl_seconds=14400)
    cdn_base = get_cdn_base_url()
    base = cdn_base or str(request.base_url).rstrip("/")
    return JSONResponse(
        {
            "ok": True,
            "short_code": short_code,
            "exp": exp,
            "sig": sig,
            "cdn_base": cdn_base or None,
            "stream_url": f"{base}/stream/{short_code}?exp={exp}&sig={sig}",
            "main_stream_url": f"{base}/api/main-stream/{short_code}?exp={exp}&sig={sig}",
            "drm": get_drm_config(),
        },
        headers=cdn_headers(max_age=300, s_maxage=300),
    )


def _get_local_loopback_origin(request: Request) -> str:
    """Resolve the live Uvicorn loopback origin (never use reverse-proxied 80/443 when PORT is set)."""
    env_port = int(os.environ.get("PORT") or 0)
    try:
        srv = request.scope.get("server") or ()
        if len(srv) >= 2 and srv[1]:
            p = int(srv[1])
            if p not in (80, 443) or not env_port:
                return f"http://127.0.0.1:{p}"
    except Exception:
        pass
    return f"http://127.0.0.1:{env_port or 8000}"


_VTT_CUE_RE = re.compile(
    r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})(.*)$"
)


def _fmt_vtt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000.0)))
    h = ms_total // 3600000
    rem = ms_total % 3600000
    m = rem // 60000
    rem = rem % 60000
    s = rem // 1000
    ms = rem % 1000
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def _shift_vtt_timestamps(vtt_text: str, offset_sec: float) -> str:
    """Shift WebVTT cue timestamps backward by offset_sec so subtitles stay lip-synced on seek/audio-switch."""
    if offset_sec <= 0.05:
        return vtt_text
    lines = vtt_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = ["WEBVTT", ""]
    i = 0
    n = len(lines)
    # Skip header
    if i < n and lines[i].lstrip("\ufeff").startswith("WEBVTT"):
        i += 1
        while i < n and lines[i].strip() != "":
            i += 1
    while i < n:
        line = lines[i]
        m = _VTT_CUE_RE.match(line.strip())
        if not m:
            # Check if this is a cue identifier line right before a timestamp line
            if i + 1 < n and _VTT_CUE_RE.match(lines[i + 1].strip()):
                i += 1
                continue
            i += 1
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2, tail = m.groups()
        t1 = int(h1 or 0) * 3600 + int(m1) * 60 + int(s1) + int(ms1) / 1000.0
        t2 = int(h2 or 0) * 3600 + int(m2) * 60 + int(s2) + int(ms2) / 1000.0
        cue_body = []
        i += 1
        while i < n and lines[i].strip() != "":
            cue_body.append(lines[i])
            i += 1
        if t2 <= offset_sec:
            continue
        nt1 = max(0.0, t1 - offset_sec)
        nt2 = max(nt1 + 0.05, t2 - offset_sec)
        out.append(f"{_fmt_vtt_ts(nt1)} --> {_fmt_vtt_ts(nt2)}{tail}")
        out.extend(cue_body)
        out.append("")
    return "\n".join(out)


_SUB_EXTRACT_LOCKS: dict[str, asyncio.Lock] = {}
_ASS_OVERRIDE_RE = re.compile(r"\{\\[^}]*\}")


def _clean_webvtt_ass_tags(vtt_text: str) -> str:
    r"""Strip raw ASS/SSA override tags and normalize ASS linebreaks for universal WebVTT rendering."""
    if not vtt_text:
        return "WEBVTT\n\n"
    cleaned = _ASS_OVERRIDE_RE.sub("", vtt_text)
    cleaned = cleaned.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    if "WEBVTT" not in cleaned[:32]:
        cleaned = "WEBVTT\n\n" + cleaned
    return cleaned


@app.api_route("/api/sub/{short_code}/{track_idx}.vtt", methods=["GET", "HEAD", "OPTIONS"])
async def api_subtitle_vtt(short_code: str, track_idx: int, request: Request, offset: float = 0.0):
    """Extract embedded subtitle stream to clean WebVTT via FFmpeg with single-flight locking, ASS sanitization, and ?offset= sync."""
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
                "Access-Control-Max-Age": "86400",
            },
        )
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    import hashlib
    import shutil
    from app.streamer.security import cdn_headers, verify_stream_token, is_signing_required

    _eff_exp = request.query_params.get("exp") or ""
    _eff_sig = request.query_params.get("sig") or ""
    if is_signing_required():
        if not verify_stream_token(short_code, _eff_exp, _eff_sig):
            raise HTTPException(status_code=403, detail="Invalid or expired stream token")

    if track_idx < 0 or track_idx > 64:
        raise HTTPException(status_code=400, detail="Invalid subtitle index")

    offset_val = max(0.0, float(offset or 0.0))
    cache_dir = "/tmp/hitler_sub_cache"
    os.makedirs(cache_dir, exist_ok=True)
    safe_key = hashlib.sha256(f"{short_code}:{track_idx}".encode("utf-8")).hexdigest()[:24]
    cache_path = os.path.join(cache_dir, f"{safe_key}.vtt")
    if os.path.exists(cache_path) and os.path.getsize(cache_path) > 10:
        with open(cache_path, "r", encoding="utf-8", errors="replace") as f:
            base_vtt = f.read()
        out_vtt = _shift_vtt_timestamps(base_vtt, offset_val) if offset_val > 0.05 else base_vtt
        hdrs = cdn_headers(max_age=86400, s_maxage=86400) if offset_val <= 0.05 else {"Cache-Control": "no-store, no-transform", "Access-Control-Allow-Origin": "*"}
        return Response(content=out_vtt, media_type="text/vtt; charset=utf-8", headers=hdrs)

    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=503, detail="ffmpeg not installed on server")

    lock = _SUB_EXTRACT_LOCKS.setdefault(safe_key, asyncio.Lock())
    async with lock:
        if os.path.exists(cache_path) and os.path.getsize(cache_path) > 10:
            with open(cache_path, "r", encoding="utf-8", errors="replace") as f:
                base_vtt = f.read()
            out_vtt = _shift_vtt_timestamps(base_vtt, offset_val) if offset_val > 0.05 else base_vtt
            hdrs = cdn_headers(max_age=86400, s_maxage=86400) if offset_val <= 0.05 else {"Cache-Control": "no-store, no-transform", "Access-Control-Allow-Origin": "*"}
            return Response(content=out_vtt, media_type="text/vtt; charset=utf-8", headers=hdrs)

        src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"
        cmd = [
            "ffmpeg", "-nostdin", "-loglevel", "error",
            "-probesize", "10000000", "-analyzeduration", "5000000",
            "-seekable", "1", "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2",
            "-i", src_url,
            "-vn", "-an", "-dn",
            "-map", f"0:s:{track_idx}",
            "-c:s", "webvtt",
            "-f", "webvtt",
            "pipe:1",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=90.0)
            if proc.returncode != 0 or not stdout:
                raise HTTPException(status_code=404, detail="Subtitle track unavailable or bitmap-only")
            vtt_text = _clean_webvtt_ass_tags(stdout.decode("utf-8", errors="replace"))
            try:
                with open(cache_path, "w", encoding="utf-8") as f:
                    f.write(vtt_text)
            except Exception:
                pass
            out_vtt = _shift_vtt_timestamps(vtt_text, offset_val) if offset_val > 0.05 else vtt_text
            hdrs = cdn_headers(max_age=86400, s_maxage=86400) if offset_val <= 0.05 else {"Cache-Control": "no-store, no-transform", "Access-Control-Allow-Origin": "*"}
            return Response(content=out_vtt, media_type="text/vtt; charset=utf-8", headers=hdrs)
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Subtitle extraction timed out")


@app.get("/api/main-stream/{short_code}")
@app.get("/api/main-stream/{short_code}/video.mp4")
async def api_main_stream(
    short_code: str,
    request: Request,
    a: int = -1,
    start: float = 0.0,
    hevc: int = 1,
    mkv: int = 0,
    force_v: int = 0,
):
    """Universal zero-buffer stream: instant HTTP 206 Range passthrough when browser-safe, copy-remux fMP4, or auto H.264 8-bit + AAC-LC."""
    import shutil
    from fastapi.responses import RedirectResponse
    from app.streamer.security import verify_stream_token, is_signing_required

    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    if is_signing_required():
        if not verify_stream_token(short_code, request.query_params.get("exp"), request.query_params.get("sig")):
            raise HTTPException(status_code=403, detail="Invalid or expired stream token")

    fdoc = None
    try:
        fdoc = await _get_file_cached(short_code)
    except Exception:
        fdoc = None

    fname = str((fdoc or {}).get("filename") or "").lower()
    tinfo = (fdoc or {}).get("tracks_info") or {}
    vtracks = tinfo.get("video_tracks") or []
    atracks = tinfo.get("audio_tracks") or []
    v0 = (vtracks[0] if vtracks else {}) or {}
    vcodec = str(v0.get("codec_name") or v0.get("codec") or "").lower()
    vpix = str(v0.get("pix_fmt") or "").lower()
    vprof = str(v0.get("profile") or "").lower()

    target_a_idx = a if a >= 0 else 0
    a0 = (atracks[target_a_idx] if atracks and 0 <= target_a_idx < len(atracks) else {}) or {}
    acodec = str(a0.get("codec_name") or a0.get("codec") or "").lower()
    achannels = int(a0.get("channels") or 0)

    is_hevc = bool(re.match(r"^(hevc|h265|hev1|hvc1)", vcodec))
    is_10bit_or_444_h264 = bool(
        re.match(r"^(h264|avc)", vcodec)
        and (any(k in vpix for k in ("10le", "10be", "12le", "444", "422")) or "high 10" in vprof or "4:4:4" in vprof)
    )
    is_bad_hevc_pix = bool(is_hevc and any(k in vpix for k in ("444", "422")))
    is_legacy_video = bool(re.match(
        r"^(mpeg1video|mpeg2video|mpeg4|msmpeg4|wmv|flv1|flashsv|vp6|vp8|vp9|vp09|av1|av01|theora|divx|xvid|vc1|rv10|rv20|rv30|rv40|h263|prores|dnxhd|svq1|svq3|mjpeg)",
        vcodec,
    ))
    is_interlaced_v = bool(v0.get("is_interlaced")) or str(v0.get("field_order") or "").lower() in ("tt", "bb", "tb", "bt")

    is_native_container = fname.endswith((".mp4", ".m4v", ".webm")) or (mkv == 1 and fname.endswith(".mkv"))
    is_safe_audio_copy = bool(acodec in ("aac", "mp3") and achannels <= 2)
    needs_audio_convert = not is_safe_audio_copy
    needs_video_transcode = bool(
        force_v == 1
        or is_legacy_video
        or is_10bit_or_444_h264
        or is_bad_hevc_pix
        or is_interlaced_v
        or (hevc == 0 and is_hevc)
    )

    # Instant HTTP 206 Range passthrough (full parallel Telegram prefetch + instant scrubbing + ZERO FFmpeg delay)
    if is_native_container and not needs_audio_convert and not needs_video_transcode and a < 0 and start <= 0.5 and force_v == 0:
        qs = f"?exp={request.query_params.get('exp')}&sig={request.query_params.get('sig')}" if request.query_params.get("sig") else ""
        from app.streamer.security import get_cdn_base_url
        _cdn = get_cdn_base_url()
        _ext = ".webm" if fname.endswith(".webm") else (".mkv" if fname.endswith(".mkv") else ".mp4")
        return RedirectResponse(url=f"{_cdn}/stream/{short_code}/video{_ext}{qs}", status_code=307)

    if not shutil.which("ffmpeg"):
        return RedirectResponse(url=f"/stream/{short_code}", status_code=307)

    src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"
    # Zero-delay seek & startup flags: fast keyframe jump (-noaccurate_seek), 256KB seek probe, HTTP range seekable
    _is_seek = start > 0.5
    cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error",
        "-probesize", "1048576" if _is_seek else "2097152",
        "-analyzeduration", "1000000" if _is_seek else "2000000",
        "-fflags", "+genpts+discardcorrupt+nobuffer+fastseek",
        "-seekable", "1",
        "-reconnect", "1", "-reconnect_streamed", "1",
    ]
    if _is_seek:
        cmd += ["-noaccurate_seek", "-ss", f"{max(0.0, float(start)):.2f}"]
    cmd += ["-i", src_url, "-map", "0:V:0?"]
    if a >= 0:
        cmd += ["-map", f"0:a:{a}?"]
    else:
        cmd += ["-map", "0:a:0?"]

    if needs_video_transcode:
        _deint = "yadif=mode=0:parity=-1:deint=1," if is_interlaced_v else ""
        _v_h = int(v0.get("height") or 0)
        _lvl = "5.1" if _v_h > 1100 else "4.2"
        cmd += [
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", _lvl,
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-vf", f"{_deint}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p",
        ]
    else:
        cmd += ["-c:v", "copy"]
        if is_hevc:
            cmd += ["-tag:v", "hvc1"]

    # Zero-CPU audio copy ONLY when already stereo AAC/MP3; otherwise universal dialogue-preserving stereo AAC-LC
    if is_safe_audio_copy:
        cmd += ["-c:a", "copy"]
    else:
        cmd += [
            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "160k", "-ac", "2", "-ar", "48000",
            "-af", "aformat=sample_fmts=fltp:sample_rates=48000,aresample=async=1:first_pts=0:ocl=stereo:lfe_mix_level=0.5:center_mix_level=0.85",
        ]

    cmd += [
        "-max_muxing_queue_size", "2048",
        "-avoid_negative_ts", "make_zero",
        "-max_interleave_delta", "0",
        "-flush_packets", "1",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset",
        "-f", "mp4",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def _gen():
        chunk_idx = 0
        try:
            while True:
                if await request.is_disconnected():
                    break
                # Flush tiny 32KB chunks first for sub-second first frame, then 128KB steady-state
                read_sz = 16384 if chunk_idx < 24 else 131072
                chunk = await proc.stdout.read(read_sz)
                if not chunk:
                    break
                chunk_idx += 1
                yield chunk
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass

    headers = {
        "Cache-Control": "no-store, no-transform",
        "Accept-Ranges": "none",
        "Access-Control-Allow-Origin": "*",
        "X-Accel-Buffering": "no",
    }
    return StreamingResponse(_gen(), media_type="video/mp4", headers=headers)



@app.api_route("/api/hls/{short_code}/master.m3u8", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_master_playlist(
    short_code: str,
    request: Request,
    da: int = 0,
    fv: int = 0,
    sub: int = -1,
):
    """Serve RFC 8216bis-22 / Eyevinn/hls-m3u8 Multivariant Master Playlist with Native Multi-Audio & Multi-Subtitle."""
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
                "Access-Control-Max-Age": "86400",
            },
        )
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    import shutil
    from app.streamer.hls import (
        build_hls_master_playlist,
        get_or_build_hls_segment,
        get_cached_hls_duration,
        set_cached_hls_duration,
    )
    from app.streamer.engine import prewarm_stream_head, resolve_telegram_duration_fast
    from app.streamer.probe import probe_tracks_from_url
    from app.streamer.security import verify_stream_token, is_signing_required

    _eff_exp = request.query_params.get("exp") or ""
    _eff_sig = request.query_params.get("sig") or ""
    if is_signing_required() and not verify_stream_token(short_code, _eff_exp, _eff_sig):
        raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=503, detail="ffmpeg not installed")

    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")

    _pw_clients = session_manager.get_all_clients()
    _is_tg_file = not str(fdoc.get("short_code") or short_code).startswith("ext_") and not fdoc.get("external_url")
    if _is_tg_file and (_pw_clients or session_manager.bot_client):
        asyncio.create_task(
            prewarm_stream_head(
                clients=_pw_clients,
                chat_id=int(fdoc.get("chat_id") or 0),
                message_id=int(fdoc.get("message_id") or 0),
                file_size=int(fdoc.get("file_size") or 0),
                file_id=fdoc.get("file_id"),
                storage_chat_id=fdoc.get("storage_chat_id"),
                storage_message_id=fdoc.get("storage_message_id"),
                bot_client=session_manager.bot_client,
                short_code=short_code,
            )
        )

    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 0.0)
    src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"

    # Ensure tracks_info is populated so master.m3u8 lists ALL audio & subtitle tracks!
    if not tinfo.get("audio_tracks") and not tinfo.get("video_tracks"):
        probed = await probe_tracks_from_url(src_url, fallback_duration=dur)
        if probed and not probed.get("error"):
            tinfo = probed
            if float(probed.get("duration") or 0.0) > 0.5:
                dur = float(probed["duration"])
            try:
                await files_col.update_one(
                    {"short_code": short_code},
                    {"$set": {"tracks_info": probed, "duration": dur}},
                )
            except Exception:
                pass

    if dur <= 0.5 and _is_tg_file and (_pw_clients or session_manager.bot_client):
        tg_dur = await resolve_telegram_duration_fast(
            clients=_pw_clients,
            chat_id=int(fdoc.get("chat_id") or 0),
            message_id=int(fdoc.get("message_id") or 0),
            file_id=fdoc.get("file_id"),
            storage_chat_id=fdoc.get("storage_chat_id"),
            storage_message_id=fdoc.get("storage_message_id"),
            bot_client=session_manager.bot_client,
        )
        if tg_dur > 0.5:
            dur = tg_dur
    if dur <= 0.5:
        fsize = int(fdoc.get("file_size") or 0)
        dur = max(60.0, min(14400.0, fsize / 250000.0)) if fsize > 0 else 1800.0
    set_cached_hls_duration(short_code, dur)

    _cdn_origin = (os.environ.get("CDN_ORIGIN") or os.environ.get("HLS_CDN_ORIGIN") or "").strip().rstrip("/")
    master_m3u8 = build_hls_master_playlist(
        short_code,
        tinfo,
        default_audio_idx=max(0, int(da)),
        force_v=int(bool(fv)),
        burn_sub=int(sub),
        exp=_eff_exp,
        sig=_eff_sig,
        cdn_origin=_cdn_origin,
    )

    # Immediately pre-warm video seg_0 and default audio seg_0 in parallel for instant <2s OTT startup!
    if request.method == "GET":
        asyncio.create_task(
            get_or_build_hls_segment(
                short_code=short_code,
                audio_idx=0,
                seg_idx=0,
                total_duration=dur,
                src_url=src_url,
                fdoc=fdoc,
                force_v=int(bool(fv)),
                burn_sub=int(sub),
                media_kind="v",
            )
        )
        asyncio.create_task(
            get_or_build_hls_segment(
                short_code=short_code,
                audio_idx=max(0, int(da)),
                seg_idx=0,
                total_duration=dur,
                src_url=src_url,
                fdoc=fdoc,
                force_v=0,
                burn_sub=-1,
                media_kind="a",
            )
        )

    headers = {
        "Cache-Control": "public, max-age=300, s-maxage=300",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Type",
    }
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(master_m3u8.encode("utf-8")))
        return Response(content=b"", media_type="application/vnd.apple.mpegurl", headers=headers)
    return Response(content=master_m3u8, media_type="application/vnd.apple.mpegurl", headers=headers)


@app.api_route("/api/hls/{short_code}/video/index.m3u8", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_video_playlist(short_code: str, request: Request, fv: int = 0, sub: int = -1):
    """Serve demuxed video-only RFC 8216bis-22 VOD HLS playlist (allows instant audio switching without video reload)."""
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Access-Control-Allow-Headers": "Range, Content-Type, Accept", "Access-Control-Max-Age": "86400"})
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    from app.streamer.hls import build_hls_playlist, get_or_build_hls_segment, get_cached_hls_duration, set_cached_hls_duration
    from app.streamer.security import verify_stream_token, is_signing_required

    _eff_exp = request.query_params.get("exp") or ""
    _eff_sig = request.query_params.get("sig") or ""
    if is_signing_required() and not verify_stream_token(short_code, _eff_exp, _eff_sig):
        raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")
    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 0.0)
    if dur <= 0.5:
        fsize = int(fdoc.get("file_size") or 0)
        dur = max(60.0, min(14400.0, fsize / 250000.0)) if fsize > 0 else 1800.0
    set_cached_hls_duration(short_code, dur)
    _cdn_origin = (os.environ.get("CDN_ORIGIN") or os.environ.get("HLS_CDN_ORIGIN") or "").strip().rstrip("/")
    playlist = build_hls_playlist(
        short_code, 0, dur,
        force_v=int(bool(fv)), burn_sub=int(sub),
        exp=_eff_exp, sig=_eff_sig, cdn_origin=_cdn_origin,
        use_cdn_range=True, media_kind="v",
    )
    if request.method == "GET":
        src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"
        asyncio.create_task(get_or_build_hls_segment(short_code=short_code, audio_idx=0, seg_idx=0, total_duration=dur, src_url=src_url, fdoc=fdoc, force_v=int(bool(fv)), burn_sub=int(sub), media_kind="v"))
    headers = {"Cache-Control": "public, max-age=3600, s-maxage=3600", "CDN-Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Content-Length, Content-Type"}
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(playlist.encode("utf-8")))
        return Response(content=b"", media_type="application/vnd.apple.mpegurl", headers=headers)
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl", headers=headers)


@app.api_route("/api/hls/{short_code}/audio/a{audio_idx}/index.m3u8", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_audio_playlist(short_code: str, audio_idx: int, request: Request):
    """Serve demuxed audio-only RFC 8216bis-22 VOD HLS playlist for instant multi-audio switching."""
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Access-Control-Allow-Headers": "Range, Content-Type, Accept", "Access-Control-Max-Age": "86400"})
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    if audio_idx < 0 or audio_idx > 32:
        raise HTTPException(status_code=400, detail="Invalid audio track")
    from app.streamer.hls import build_hls_playlist, get_or_build_hls_segment, get_cached_hls_duration, set_cached_hls_duration
    from app.streamer.security import verify_stream_token, is_signing_required

    _eff_exp = request.query_params.get("exp") or ""
    _eff_sig = request.query_params.get("sig") or ""
    if is_signing_required() and not verify_stream_token(short_code, _eff_exp, _eff_sig):
        raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")
    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 0.0)
    if dur <= 0.5:
        fsize = int(fdoc.get("file_size") or 0)
        dur = max(60.0, min(14400.0, fsize / 250000.0)) if fsize > 0 else 1800.0
    set_cached_hls_duration(short_code, dur)
    _cdn_origin = (os.environ.get("CDN_ORIGIN") or os.environ.get("HLS_CDN_ORIGIN") or "").strip().rstrip("/")
    playlist = build_hls_playlist(
        short_code, audio_idx, dur,
        force_v=0, burn_sub=-1,
        exp=_eff_exp, sig=_eff_sig, cdn_origin=_cdn_origin,
        use_cdn_range=True, media_kind="a",
    )
    if request.method == "GET":
        src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"
        asyncio.create_task(get_or_build_hls_segment(short_code=short_code, audio_idx=audio_idx, seg_idx=0, total_duration=dur, src_url=src_url, fdoc=fdoc, force_v=0, burn_sub=-1, media_kind="a"))
    headers = {"Cache-Control": "public, max-age=3600, s-maxage=3600", "CDN-Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Content-Length, Content-Type"}
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(playlist.encode("utf-8")))
        return Response(content=b"", media_type="application/vnd.apple.mpegurl", headers=headers)
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl", headers=headers)


@app.api_route("/api/hls/{short_code}/sub/s{sub_idx}/index.m3u8", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_subtitle_playlist(short_code: str, sub_idx: int, request: Request):
    """Serve RFC 8216bis-22 WebVTT subtitle media playlist for native HLS multi-subtitle playback."""
    if request.method == "OPTIONS":
        return Response(status_code=204, headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS", "Access-Control-Allow-Headers": "Range, Content-Type, Accept", "Access-Control-Max-Age": "86400"})
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    if sub_idx < 0 or sub_idx > 64:
        raise HTTPException(status_code=400, detail="Invalid subtitle track")
    from app.streamer.hls import build_hls_subtitle_playlist, get_cached_hls_duration
    from app.streamer.security import verify_stream_token, is_signing_required

    _eff_exp = request.query_params.get("exp") or ""
    _eff_sig = request.query_params.get("sig") or ""
    if is_signing_required() and not verify_stream_token(short_code, _eff_exp, _eff_sig):
        raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")
    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 1800.0)
    _cdn_origin = (os.environ.get("CDN_ORIGIN") or os.environ.get("HLS_CDN_ORIGIN") or "").strip().rstrip("/")
    playlist = build_hls_subtitle_playlist(short_code, sub_idx, dur, exp=_eff_exp, sig=_eff_sig, cdn_origin=_cdn_origin)
    headers = {"Cache-Control": "public, max-age=3600, s-maxage=3600", "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Content-Length, Content-Type"}
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(playlist.encode("utf-8")))
        return Response(content=b"", media_type="application/vnd.apple.mpegurl", headers=headers)
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl", headers=headers)


@app.api_route("/api/hls/{short_code}/sub/s{sub_idx}/full.vtt", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_subtitle_vtt(short_code: str, sub_idx: int, request: Request):
    """Serve HLS-synced WebVTT subtitle file with X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0."""
    resp = await api_subtitle_vtt(short_code=short_code, track_idx=sub_idx, request=request, offset=0.0)
    if request.method in ("OPTIONS", "HEAD") or getattr(resp, "status_code", 200) != 200:
        return resp
    body = resp.body.decode("utf-8", errors="replace") if isinstance(resp.body, (bytes, bytearray)) else str(resp.body or "")
    if "X-TIMESTAMP-MAP=" not in body[:180]:
        if body.startswith("WEBVTT"):
            first_nl = body.find("\n")
            if first_nl >= 0:
                body = body[:first_nl + 1] + "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n" + body[first_nl + 1:]
            else:
                body = "WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\n"
        else:
            body = "WEBVTT\nX-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\n" + body
    hdrs = dict(resp.headers)
    hdrs.pop("content-length", None)
    hdrs.pop("Content-Length", None)
    hdrs["Access-Control-Allow-Origin"] = "*"
    return Response(content=body, media_type="text/vtt; charset=utf-8", headers=hdrs)


@app.api_route("/api/hls/{short_code}/a{audio_idx}/index.m3u8", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_playlist(
    short_code: str,
    audio_idx: int,
    request: Request,
    fv: int = 0,
    sub: int = -1,
    _token_exp: str = "",
    _token_sig: str = "",
):
    """Serve RFC 8216 Virtual-VOD HLS playlist (.m3u8) with instant cache check, direct session/bot resolution, and Cloudflare CDN headers."""
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
                "Access-Control-Max-Age": "86400",
            },
        )
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    import shutil
    from app.streamer.hls import (
        build_hls_playlist,
        get_or_build_hls_segment,
        get_cached_hls_duration,
        set_cached_hls_duration,
    )
    from app.streamer.engine import prewarm_stream_head, resolve_telegram_duration_fast
    from app.streamer.probe import probe_tracks_from_url
    from app.streamer.security import verify_stream_token, is_signing_required

    _eff_exp = request.query_params.get("exp") or ""
    _eff_sig = request.query_params.get("sig") or ""
    if is_signing_required():
        if not verify_stream_token(short_code, _eff_exp, _eff_sig):
            raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    if audio_idx < 0 or audio_idx > 32:
        raise HTTPException(status_code=400, detail="Invalid audio track")
    if not shutil.which("ffmpeg"):
        raise HTTPException(status_code=503, detail="ffmpeg not installed")

    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")

    # Immediately warm Telegram session string / bot pool & head chunks in RAM for zero-latency FFmpeg reads
    _pw_clients = session_manager.get_all_clients()
    _is_tg_file = not str(fdoc.get("short_code") or short_code).startswith("ext_") and not fdoc.get("external_url")
    if _is_tg_file and (_pw_clients or session_manager.bot_client):
        asyncio.create_task(
            prewarm_stream_head(
                clients=_pw_clients,
                chat_id=int(fdoc.get("chat_id") or 0),
                message_id=int(fdoc.get("message_id") or 0),
                file_size=int(fdoc.get("file_size") or 0),
                file_id=fdoc.get("file_id"),
                storage_chat_id=fdoc.get("storage_chat_id"),
                storage_message_id=fdoc.get("storage_message_id"),
                bot_client=session_manager.bot_client,
                short_code=short_code,
            )
        )

    # 1. Direct cache check first (RAM -> MongoDB tracks_info -> MongoDB duration)
    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 0.0)
    src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"

    # 2. Fast direct Telegram session-string / bot metadata lookup if duration not yet cached
    if dur <= 0.5 and _is_tg_file and (_pw_clients or session_manager.bot_client):
        tg_dur = await resolve_telegram_duration_fast(
            clients=_pw_clients,
            chat_id=int(fdoc.get("chat_id") or 0),
            message_id=int(fdoc.get("message_id") or 0),
            file_id=fdoc.get("file_id"),
            storage_chat_id=fdoc.get("storage_chat_id"),
            storage_message_id=fdoc.get("storage_message_id"),
            bot_client=session_manager.bot_client,
        )
        if tg_dur > 0.5:
            dur = tg_dur
            set_cached_hls_duration(short_code, dur)
            try:
                await files_col.update_one({"short_code": short_code}, {"$set": {"duration": dur}})
            except Exception:
                pass

    # 3. Fallback Range-assisted ffprobe via local loopback (reads from hot RAM chunks)
    if dur <= 0.5:
        probed = await probe_tracks_from_url(src_url, fallback_duration=dur)
        if probed and not probed.get("error"):
            dur = float(probed.get("duration") or 0.0)
            if dur > 0.5:
                set_cached_hls_duration(short_code, dur)
                try:
                    await files_col.update_one(
                        {"short_code": short_code},
                        {"$set": {"tracks_info": probed, "duration": dur}},
                    )
                except Exception:
                    pass

    # 4. Never fail HLS playlist with 404 if file exists: safe bitrate-based estimate fallback
    if dur <= 0.5:
        fsize = int(fdoc.get("file_size") or 0)
        if fsize > 0:
            dur = max(60.0, min(14400.0, fsize / 250000.0))
        else:
            dur = 1800.0

    set_cached_hls_duration(short_code, dur)

    _exp_val = _eff_exp
    _sig_val = _eff_sig
    _cdn_origin = (os.environ.get("CDN_ORIGIN") or os.environ.get("HLS_CDN_ORIGIN") or "").strip().rstrip("/")
    playlist = build_hls_playlist(
        short_code,
        audio_idx,
        dur,
        force_v=int(bool(fv)),
        burn_sub=int(sub),
        exp=_exp_val,
        sig=_sig_val,
        cdn_origin=_cdn_origin,
        use_cdn_range=True,
    )

    # Proactively build fast-start seg_0 (0-2s) with 100% CPU priority; seg_0 auto-schedules progressive seg_1..N prewarm
    if request.method == "GET":
        asyncio.create_task(
            get_or_build_hls_segment(
                short_code=short_code,
                audio_idx=audio_idx,
                seg_idx=0,
                total_duration=dur,
                src_url=src_url,
                fdoc=fdoc,
                force_v=int(bool(fv)),
                prewarm_next=True,
                is_background=False,
                burn_sub=int(sub),
            )
        )

    headers = {
        "Cache-Control": "public, max-age=3600, s-maxage=3600",
        "CDN-Cache-Control": "public, max-age=3600",
        "Cloudflare-CDN-Cache-Control": "public, max-age=3600",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Type",
    }
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(playlist.encode("utf-8")))
        return Response(content=b"", media_type="application/vnd.apple.mpegurl", headers=headers)
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl", headers=headers)


@app.api_route("/api/hls/{short_code}/a{audio_idx}/seg_{seg_idx}.ts", methods=["GET", "HEAD", "OPTIONS"])
async def api_hls_segment(
    short_code: str,
    audio_idx: int,
    seg_idx: int,
    request: Request,
    fv: int = 0,
    sub: int = -1,
):
    """Serve 4-second MPEG-TS HLS segment from RAM/disk cache or on-demand FFmpeg with 7-day Cloudflare CDN caching."""
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept",
                "Access-Control-Max-Age": "86400",
            },
        )
    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")
    from app.streamer.hls import get_or_build_hls_segment, get_cached_hls_duration
    from app.streamer.engine import prewarm_stream_head
    from app.streamer.security import verify_stream_token, is_signing_required

    if is_signing_required():
        if not verify_stream_token(short_code, request.query_params.get("exp"), request.query_params.get("sig")):
            raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    if audio_idx < 0 or audio_idx > 32 or seg_idx < 0 or seg_idx > 50000:
        raise HTTPException(status_code=400, detail="Invalid HLS segment parameters")

    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")

    _pw_clients = session_manager.get_all_clients()
    if not str(fdoc.get("short_code") or short_code).startswith("ext_") and not fdoc.get("external_url") and (_pw_clients or session_manager.bot_client):
        asyncio.create_task(
            prewarm_stream_head(
                clients=_pw_clients,
                chat_id=int(fdoc.get("chat_id") or 0),
                message_id=int(fdoc.get("message_id") or 0),
                file_size=int(fdoc.get("file_size") or 0),
                file_id=fdoc.get("file_id"),
                storage_chat_id=fdoc.get("storage_chat_id"),
                storage_message_id=fdoc.get("storage_message_id"),
                bot_client=session_manager.bot_client,
                short_code=short_code,
            )
        )

    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 0.0)
    src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"

    seg_bytes = await get_or_build_hls_segment(
        short_code=short_code,
        audio_idx=audio_idx,
        seg_idx=seg_idx,
        total_duration=dur,
        src_url=src_url,
        fdoc=fdoc,
        force_v=int(bool(fv)),
        prewarm_next=True,
        is_background=False,
        burn_sub=int(sub),
    )
    if not seg_bytes:
        raise HTTPException(status_code=503, detail="HLS segment temporarily unavailable")

    return _build_cdn_segment_response(request, seg_bytes, short_code, audio_idx, seg_idx, int(bool(fv)), int(sub))


def _build_cdn_segment_response(
    request: Request,
    seg_bytes: bytes,
    short_code: str,
    audio_idx: int,
    seg_idx: int,
    force_v: int = 0,
    burn_sub: int = -1,
    media_kind: str = "av",
) -> Response:
    """Build a Cloudflare-edge-cacheable 200/206/304 MPEG-TS response with strong ETag, Range support, and zero Set-Cookie."""
    total_len = len(seg_bytes)
    etag = '"' + hashlib.sha256(f"{short_code}:{media_kind}:a{audio_idx}:s{seg_idx}:fv{force_v}:sub{burn_sub}:{total_len}".encode("utf-8")).hexdigest()[:24] + '"'
    headers = {
        "Cache-Control": "public, max-age=2592000, s-maxage=2592000, immutable",
        "CDN-Cache-Control": "public, max-age=2592000, immutable",
        "Cloudflare-CDN-Cache-Control": "public, max-age=2592000, immutable",
        "ETag": etag,
        "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT",
        "Accept-Ranges": "bytes",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Content-Type, ETag, Accept-Ranges",
    }
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)

    range_hdr = (request.headers.get("range") or "").strip()
    if range_hdr.startswith("bytes="):
        spec = range_hdr[6:].split(",", 1)[0].strip()
        if "-" in spec:
            start_s, end_s = spec.split("-", 1)
            try:
                if start_s == "":
                    suffix = int(end_s)
                    start = max(0, total_len - suffix)
                    end = total_len - 1
                else:
                    start = int(start_s)
                    end = int(end_s) if end_s else total_len - 1
                if 0 <= start <= end < total_len:
                    chunk = seg_bytes[start : end + 1]
                    headers["Content-Range"] = f"bytes {start}-{end}/{total_len}"
                    headers["Content-Length"] = str(len(chunk))
                    if request.method == "HEAD":
                        return Response(content=b"", status_code=206, media_type="video/mp2t", headers=headers)
                    return Response(content=chunk, status_code=206, media_type="video/mp2t", headers=headers)
            except ValueError:
                pass

    headers["Content-Length"] = str(total_len)
    if request.method == "HEAD":
        return Response(content=b"", media_type="video/mp2t", headers=headers)
    return Response(content=seg_bytes, media_type="video/mp2t", headers=headers)


@app.api_route("/range/{token}.{ext}", methods=["GET", "HEAD", "OPTIONS"])
async def api_cdn_range_hls(token: str, ext: str, request: Request):
    """High-speed CDN-style HLS endpoint (/range/<opaque_token>.<ext>) with zero query strings for 100% Cloudflare Free edge caching."""
    if request.method == "OPTIONS":
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                "Access-Control-Allow-Headers": "Range, Content-Type, Accept, If-None-Match",
                "Access-Control-Max-Age": "86400",
            },
        )
    ext_l = (ext or "").strip().lower()
    from app.streamer.hls import (
        HLS_ALLOWED_CDN_EXTS,
        decode_hls_range_token,
        decode_hls_playlist_token,
        get_or_build_hls_segment,
        get_cached_hls_duration,
    )
    from app.streamer.engine import prewarm_stream_head
    from app.streamer.security import verify_stream_token, is_signing_required

    if ext_l == "m3u8":
        pl = decode_hls_playlist_token(token)
        if not pl:
            raise HTTPException(status_code=403, detail="Invalid HLS playlist token")
        if is_signing_required() and not verify_stream_token(pl["short_code"], pl.get("exp"), pl.get("sig")):
            raise HTTPException(status_code=403, detail="Invalid or expired stream token")
        return await api_hls_playlist(
            short_code=pl["short_code"],
            audio_idx=pl["audio_idx"],
            request=request,
            fv=pl["force_v"],
            sub=pl["burn_sub"],
            _token_exp=str(pl.get("exp") or ""),
            _token_sig=str(pl.get("sig") or ""),
        )

    if ext_l not in HLS_ALLOWED_CDN_EXTS:
        raise HTTPException(status_code=404, detail="Unsupported CDN segment extension")

    meta = decode_hls_range_token(token)
    if not meta:
        raise HTTPException(status_code=403, detail="Invalid CDN segment token")

    runtime = await get_settings()
    if runtime.get("streaming_enabled") is False:
        raise HTTPException(status_code=403, detail="Streaming is currently disabled")

    short_code = meta["short_code"]
    audio_idx = int(meta["audio_idx"])
    seg_idx = int(meta["seg_idx"])
    fv = int(bool(meta["force_v"]))
    sub = int(meta["burn_sub"])
    mk = str(meta.get("media_kind") or "av")

    if is_signing_required():
        if not verify_stream_token(short_code, meta.get("exp"), meta.get("sig")):
            raise HTTPException(status_code=403, detail="Invalid or expired stream token")
    if audio_idx < 0 or audio_idx > 32 or seg_idx < 0 or seg_idx > 50000:
        raise HTTPException(status_code=400, detail="Invalid HLS segment parameters")

    fdoc = await _get_file_cached(short_code)
    if not fdoc:
        raise HTTPException(status_code=404, detail="File not found")

    _pw_clients = session_manager.get_all_clients()
    if not str(fdoc.get("short_code") or short_code).startswith("ext_") and not fdoc.get("external_url") and (_pw_clients or session_manager.bot_client):
        asyncio.create_task(
            prewarm_stream_head(
                clients=_pw_clients,
                chat_id=int(fdoc.get("chat_id") or 0),
                message_id=int(fdoc.get("message_id") or 0),
                file_size=int(fdoc.get("file_size") or 0),
                file_id=fdoc.get("file_id"),
                storage_chat_id=fdoc.get("storage_chat_id"),
                storage_message_id=fdoc.get("storage_message_id"),
                bot_client=session_manager.bot_client,
                short_code=short_code,
            )
        )

    tinfo = fdoc.get("tracks_info") if isinstance(fdoc.get("tracks_info"), dict) else {}
    dur = get_cached_hls_duration(short_code) or float(tinfo.get("duration") or fdoc.get("duration") or 0.0)
    src_url = f"{_get_local_loopback_origin(request)}/stream/{short_code}"

    seg_bytes = await get_or_build_hls_segment(
        short_code=short_code,
        audio_idx=audio_idx,
        seg_idx=seg_idx,
        total_duration=dur,
        src_url=src_url,
        fdoc=fdoc,
        force_v=fv,
        prewarm_next=True,
        is_background=False,
        burn_sub=sub,
        media_kind=mk,
    )
    if not seg_bytes:
        raise HTTPException(status_code=503, detail="HLS segment temporarily unavailable")

    return _build_cdn_segment_response(request, seg_bytes, short_code, audio_idx, seg_idx, fv, sub, media_kind=mk)


@app.get("/tv", response_class=HTMLResponse)
async def tv_pairing_page(request: Request):
    return templates.TemplateResponse(request, "tv.html", {"request": request})


@app.post("/tv/new-code")
async def tv_new_code():
    now = _tv_time.time()
    code = _tv_make_unique_code()
    rec = {
        "code": code,
        "created_at": now,
        "expires_at": now + _TV_CODE_TTL_SEC,
        "paired": False,
        "watch_url": "",
        "stream_url": "",
    }
    _TV_PAIR_CODES[code] = rec
    try:
        if db is not None:
            await db["tv_pair_codes"].update_one(
                {"code": code},
                {"$set": rec},
                upsert=True,
            )
    except Exception:
        pass
    return JSONResponse({"ok": True, "code": code, "expires_in": _TV_CODE_TTL_SEC})


@app.get("/tv/code-status")
async def tv_code_status(code: str = ""):
    code = (code or "").strip()
    if not code.isdigit() or len(code) != 4:
        return JSONResponse({"active": False, "paired": False, "error": "Invalid code"})
    now = _tv_time.time()
    _tv_prune_codes()
    rec = _TV_PAIR_CODES.get(code)
    if not rec:
        try:
            if db is not None:
                doc = await db["tv_pair_codes"].find_one({"code": code})
                if doc and float(doc.get("expires_at", 0)) > now:
                    rec = {
                        "code": doc.get("code", code),
                        "created_at": float(doc.get("created_at", now)),
                        "expires_at": float(doc.get("expires_at", now)),
                        "paired": bool(doc.get("paired", False)),
                        "watch_url": str(doc.get("watch_url", "")),
                        "stream_url": str(doc.get("stream_url", "")),
                    }
                    _TV_PAIR_CODES[code] = rec
        except Exception:
            pass
    if not rec or float(rec.get("expires_at", 0)) <= now:
        return JSONResponse({"active": False, "paired": False, "expires_in": 0})
    return JSONResponse({
        "active": True,
        "paired": bool(rec.get("paired")),
        "watch_url": rec.get("watch_url", "") if rec.get("paired") else "",
        "stream_url": rec.get("stream_url", "") if rec.get("paired") else "",
        "expires_in": max(0, int(float(rec.get("expires_at", now)) - now)),
    })


@app.post("/tv/pair")
async def tv_pair_device(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON payload"}, status_code=400)
    code = str(body.get("code", "")).strip()
    watch_url = str(body.get("watch_url", "")).strip()
    stream_url = str(body.get("stream_url", "")).strip()
    if not code.isdigit() or len(code) != 4:
        return JSONResponse({"error": "Enter the 4-digit code shown on your TV."}, status_code=400)
    if not watch_url or not (watch_url.startswith("http://") or watch_url.startswith("https://") or watch_url.startswith("/")):
        return JSONResponse({"error": "Missing valid watch URL."}, status_code=400)
    if "mode=tv" not in watch_url:
        watch_url = watch_url + ("&" if "?" in watch_url else "?") + "mode=tv"

    now = _tv_time.time()
    _tv_prune_codes()
    rec = _TV_PAIR_CODES.get(code)
    if not rec:
        try:
            if db is not None:
                doc = await db["tv_pair_codes"].find_one({"code": code})
                if doc and float(doc.get("expires_at", 0)) > now:
                    rec = {
                        "code": code,
                        "created_at": float(doc.get("created_at", now)),
                        "expires_at": float(doc.get("expires_at", now)),
                    }
        except Exception:
            pass
    if not rec or float(rec.get("expires_at", 0)) <= now:
        return JSONResponse({"error": "TV pairing code expired or not found. Check your TV screen."}, status_code=404)

    rec.update({
        "paired": True,
        "watch_url": watch_url,
        "stream_url": stream_url,
        "paired_at": now,
        "expires_at": now + 120,
    })
    _TV_PAIR_CODES[code] = rec
    try:
        if db is not None:
            await db["tv_pair_codes"].update_one(
                {"code": code},
                {"$set": rec},
                upsert=True,
            )
    except Exception:
        pass
    return JSONResponse({"ok": True, "code": code, "watch_url": watch_url})


if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False, loop="auto", http="auto", backlog=4096, timeout_keep_alive=120)
