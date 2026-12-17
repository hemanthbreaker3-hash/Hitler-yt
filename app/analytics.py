"""Real MongoDB-backed traffic, bandwidth, user deduplication, and system analytics."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import platform
import shutil
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

_PROCESS_START = time.monotonic()

# In-memory batched counters flushed periodically to MongoDB
_lock = asyncio.Lock()
_pending_counters: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
_pending_visitors: dict[str, set[str]] = defaultdict(set)
_pending_stream_bytes = 0
_pending_download_bytes = 0
_flush_task: asyncio.Task | None = None

_SKIP_PAGEVIEW_PREFIXES = (
    "/static/",
    "/api/",
    "/stream/",
    "/dl/",
    "/remux/",
    "/subtitle/",
    "/_tgstream/",
    "/health",
    "/pwa-",
    "/manifest",
    "/sw.js",
    "/favicon",
    "/robots.txt",
    "/ads.txt",
    "/admin",
)


def _today_str(dt: datetime | None = None) -> str:
    d = dt or datetime.now(timezone.utc)
    return d.strftime("%Y-%m-%d")


def _format_bytes(num: int | float) -> str:
    n = float(max(0, num or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024.0 or unit == "TB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.2f} TB"


def _format_uptime(seconds: float) -> str:
    s = int(max(0, seconds))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def is_trackable_pageview(path: str, method: str) -> bool:
    if method != "GET":
        return False
    p = str(path or "/")
    if p.startswith(_SKIP_PAGEVIEW_PREFIXES):
        return False
    return True


def record_pageview(visitor_hash: str, platform_tag: str = "web") -> None:
    day = _today_str()
    _pending_counters[day]["page_views"] += 1
    if platform_tag == "app":
        _pending_counters[day]["app_requests"] += 1
    if visitor_hash:
        _pending_visitors[day].add(visitor_hash)


def record_stream_request(visitor_hash: str = "", bytes_sent: int = 0) -> None:
    global _pending_stream_bytes
    day = _today_str()
    _pending_counters[day]["stream_requests"] += 1
    if bytes_sent > 0:
        _pending_counters[day]["stream_bytes"] += int(bytes_sent)
        _pending_stream_bytes += int(bytes_sent)
    if visitor_hash:
        _pending_visitors[day].add(visitor_hash)


def record_download_request(visitor_hash: str = "", bytes_sent: int = 0) -> None:
    global _pending_download_bytes
    day = _today_str()
    _pending_counters[day]["download_requests"] += 1
    if bytes_sent > 0:
        _pending_counters[day]["download_bytes"] += int(bytes_sent)
        _pending_download_bytes += int(bytes_sent)
    if visitor_hash:
        _pending_visitors[day].add(visitor_hash)


async def flush_traffic_metrics(db) -> None:
    """Flush batched traffic counters & unique visitor hashes into MongoDB."""
    async with _lock:
        if not _pending_counters and not _pending_visitors:
            return
        counters_snap = {d: dict(vals) for d, vals in _pending_counters.items()}
        visitors_snap = {d: list(vals) for d, vals in _pending_visitors.items()}
        _pending_counters.clear()
        _pending_visitors.clear()

    now = datetime.now(timezone.utc)
    col = db.traffic_daily
    vcol = db.traffic_visitors
    for day, inc_map in counters_snap.items():
        try:
            clean_inc = {k: int(v) for k, v in inc_map.items() if int(v) > 0}
            if clean_inc:
                await col.update_one(
                    {"date": day},
                    {"$inc": clean_inc, "$set": {"updated_at": now}},
                    upsert=True,
                )
        except Exception as exc:
            logger.debug("traffic_daily flush error: %s", exc)

    for day, hashes in visitors_snap.items():
        for vh in hashes[:5000]:
            try:
                await vcol.update_one(
                    {"date": day, "visitor_id": vh},
                    {"$set": {"last_seen": now}, "$setOnInsert": {"first_seen": now, "platform": "web"}},
                    upsert=True,
                )
            except Exception as exc:
                logger.debug("traffic_visitors flush error: %s", exc)


async def _periodic_flush_loop(db, interval_sec: float = 5.0) -> None:
    while True:
        try:
            await asyncio.sleep(interval_sec)
            await flush_traffic_metrics(db)
        except asyncio.CancelledError:
            try:
                await flush_traffic_metrics(db)
            except Exception:
                pass
            break
        except Exception as exc:
            logger.debug("analytics flush loop error: %s", exc)


def start_analytics_flusher(db) -> None:
    global _flush_task
    if _flush_task is None or _flush_task.done():
        _flush_task = asyncio.create_task(_periodic_flush_loop(db))


async def stop_analytics_flusher(db) -> None:
    global _flush_task
    if _flush_task and not _flush_task.done():
        _flush_task.cancel()
        try:
            await _flush_task
        except asyncio.CancelledError:
            pass
    _flush_task = None
    await flush_traffic_metrics(db)


def get_system_resources() -> dict[str, Any]:
    """Read real CPU, RAM, Disk, Network, and process memory metrics without crashing."""
    info: dict[str, Any] = {
        "cpu_percent": 0.0,
        "cpu_count": os.cpu_count() or 1,
        "load_avg": [0.0, 0.0, 0.0],
        "ram_used": 0,
        "ram_total": 0,
        "ram_percent": 0.0,
        "disk_used": 0,
        "disk_total": 0,
        "disk_percent": 0.0,
        "net_rx_bytes": 0,
        "net_tx_bytes": 0,
        "process_rss": 0,
        "uptime_sec": time.monotonic() - _PROCESS_START,
        "platform": f"{platform.system()} {platform.release()}",
    }
    try:
        info["load_avg"] = list(os.getloadavg())
    except Exception:
        pass

    try:
        disk = shutil.disk_usage("/")
        info["disk_total"] = int(disk.total)
        info["disk_used"] = int(disk.used)
        info["disk_percent"] = (disk.used / disk.total * 100.0) if disk.total else 0.0
    except Exception:
        pass

    # Prefer psutil if installed
    used_psutil = False
    try:
        import psutil  # type: ignore

        info["cpu_percent"] = float(psutil.cpu_percent(interval=0.1))
        vm = psutil.virtual_memory()
        info["ram_total"] = int(vm.total)
        info["ram_used"] = int(vm.used)
        info["ram_percent"] = float(vm.percent)
        net = psutil.net_io_counters()
        if net:
            info["net_rx_bytes"] = int(net.bytes_recv)
            info["net_tx_bytes"] = int(net.bytes_sent)
        proc = psutil.Process(os.getpid())
        info["process_rss"] = int(proc.memory_info().rss)
        used_psutil = True
    except Exception:
        pass

    if not used_psutil:
        # Lightweight Linux /proc fallback
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                mem: dict[str, int] = {}
                for line in fh:
                    parts = line.split()
                    if len(parts) >= 2:
                        mem[parts[0].rstrip(":")] = int(parts[1]) * 1024
            total = mem.get("MemTotal", 0)
            avail = mem.get("MemAvailable", mem.get("MemFree", 0))
            if total > 0:
                used = max(0, total - avail)
                info["ram_total"] = total
                info["ram_used"] = used
                info["ram_percent"] = used / total * 100.0
        except Exception:
            pass
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        info["process_rss"] = int(line.split()[1]) * 1024
                        break
        except Exception:
            pass
        try:
            with open("/proc/net/dev", "r", encoding="utf-8") as fh:
                rx = tx = 0
                for line in fh.readlines()[2:]:
                    if ":" not in line:
                        continue
                    iface, data = line.split(":", 1)
                    if iface.strip() == "lo":
                        continue
                    cols = data.split()
                    if len(cols) >= 9:
                        rx += int(cols[0])
                        tx += int(cols[8])
                info["net_rx_bytes"] = rx
                info["net_tx_bytes"] = tx
        except Exception:
            pass
        if info["load_avg"][0] > 0 and info["cpu_count"] > 0:
            info["cpu_percent"] = min(100.0, (info["load_avg"][0] / info["cpu_count"]) * 100.0)

    return info


async def collect_traffic_snapshot(db, active_clients: int = 0) -> dict[str, Any]:
    """Aggregate real cross-platform user counts, traffic trends, resources, and DB stats."""
    # Ensure latest in-memory increments are visible
    try:
        await flush_traffic_metrics(db)
    except Exception:
        pass

    now = datetime.now(timezone.utc)
    today = _today_str(now)
    d7 = _today_str(now - timedelta(days=6))
    d30 = _today_str(now - timedelta(days=29))
    cutoff_30d = now - timedelta(days=30)

    users_col = db.users
    files_col = db.files
    traffic_col = db.traffic_daily
    visitors_col = db.traffic_visitors

    async def _safe_count(col, query: dict | None = None) -> int:
        try:
            return int(await col.count_documents(query or {}))
        except Exception:
            return 0

    total_bot_users = await _safe_count(users_col)
    active_bot_users = await _safe_count(
        users_col,
        {
            "$or": [
                {"last_seen": {"$gte": cutoff_30d}},
                {"last_active": {"$gte": cutoff_30d}},
                {"updated_at": {"$gte": cutoff_30d}},
            ]
        },
    )
    inactive_bot_users = max(0, total_bot_users - active_bot_users)

    # FileStore bot users (optional separate collection)
    fs_users_total = await _safe_count(db.filestore_users)

    # App users & website users (optional collections)
    app_users_total = await _safe_count(db.app_users)
    web_visitors_all = 0
    try:
        distinct_web = await visitors_col.distinct("visitor_id")
        web_visitors_all = len(distinct_web)
    except Exception:
        web_visitors_all = await _safe_count(visitors_col)

    # Cross-platform deduplicated total users
    # If users have a shared canonical_id / tg_user_id we deduplicate cleanly
    dedup_ids: set[str] = set()
    try:
        async for doc in users_col.find({}, {"user_id": 1}).limit(50000):
            uid = doc.get("user_id")
            if uid is not None:
                dedup_ids.add(f"tg:{uid}")
    except Exception:
        pass
    try:
        async for doc in db.filestore_users.find({}, {"user_id": 1}).limit(50000):
            uid = doc.get("user_id")
            if uid is not None:
                dedup_ids.add(f"tg:{uid}")
    except Exception:
        pass
    try:
        async for doc in db.app_users.find({}, {"user_id": 1, "tg_user_id": 1, "device_id": 1}).limit(50000):
            tg_uid = doc.get("tg_user_id") or doc.get("user_id")
            dev_id = doc.get("device_id")
            if tg_uid is not None:
                dedup_ids.add(f"tg:{tg_uid}")
            elif dev_id:
                dedup_ids.add(f"app:{dev_id}")
    except Exception:
        pass
    dedup_registered_users = len(dedup_ids) if dedup_ids else (total_bot_users + app_users_total)
    total_cross_platform_unique = dedup_registered_users + web_visitors_all

    async def _sum_range(start_date: str) -> dict[str, int]:
        totals = {
            "page_views": 0,
            "stream_requests": 0,
            "download_requests": 0,
            "stream_bytes": 0,
            "download_bytes": 0,
            "app_requests": 0,
        }
        try:
            async for doc in traffic_col.find({"date": {"$gte": start_date}}):
                for k in totals:
                    totals[k] += int(doc.get(k) or 0)
        except Exception:
            pass
        return totals

    async def _unique_visitors_range(start_date: str) -> int:
        try:
            res = await visitors_col.distinct("visitor_id", {"date": {"$gte": start_date}})
            return len(res)
        except Exception:
            return 0

    daily = await _sum_range(today)
    weekly = await _sum_range(d7)
    monthly = await _sum_range(d30)
    daily["visitors"] = await _unique_visitors_range(today)
    weekly["visitors"] = await _unique_visitors_range(d7)
    monthly["visitors"] = await _unique_visitors_range(d30)

    # All-time aggregates
    all_time = await _sum_range("1970-01-01")
    all_time["visitors"] = web_visitors_all

    total_files = await _safe_count(files_col)
    total_catalog_pages = await _safe_count(db.catalog_pages)
    total_views = 0
    try:
        agg = await files_col.aggregate([{"$group": {"_id": None, "views": {"$sum": {"$ifNull": ["$access_count", 0]}}}}]).to_list(1)
        if agg:
            total_views = int(agg[0].get("views") or 0)
    except Exception:
        pass

    active_server_downloads = await _safe_count(
        db.server_downloads,
        {"status": {"$in": ["queued", "downloading", "ready", "transferring"]}},
    )
    completed_server_downloads = await _safe_count(db.server_downloads, {"status": "completed"})

    # MongoDB dbStats
    db_stats: dict[str, Any] = {}
    try:
        raw_stats = await db.command("dbStats")
        db_stats = {
            "db_name": raw_stats.get("db", ""),
            "collections": int(raw_stats.get("collections") or 0),
            "objects": int(raw_stats.get("objects") or 0),
            "data_size": int(raw_stats.get("dataSize") or 0),
            "storage_size": int(raw_stats.get("storageSize") or 0),
            "index_size": int(raw_stats.get("indexSize") or 0),
            "indexes": int(raw_stats.get("indexes") or 0),
        }
    except Exception as exc:
        logger.debug("dbStats failed: %s", exc)
        db_stats = {"error": str(exc)}

    sys_info = get_system_resources()

    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        "users": {
            "bot_total": total_bot_users,
            "bot_active": active_bot_users,
            "bot_inactive": inactive_bot_users,
            "filestore_total": fs_users_total,
            "app_total": app_users_total,
            "web_visitors_total": web_visitors_all,
            "dedup_registered": dedup_registered_users,
            "cross_platform_unique": total_cross_platform_unique,
        },
        "traffic": {
            "daily": daily,
            "weekly": weekly,
            "monthly": monthly,
            "all_time": all_time,
        },
        "content": {
            "files": total_files,
            "catalog_pages": total_catalog_pages,
            "playback_views": total_views,
            "active_server_downloads": active_server_downloads,
            "completed_server_downloads": completed_server_downloads,
            "active_clients": active_clients,
        },
        "system": sys_info,
        "db_stats": db_stats,
    }


TRAFFIC_TOTAL_PAGES = 4


def render_traffic_page(snap: dict[str, Any], page: int = 1) -> tuple[str, int]:
    """Render one page of the HTML Telegram /traffic dashboard."""
    p = max(1, min(TRAFFIC_TOTAL_PAGES, int(page or 1)))
    u = snap["users"]
    t = snap["traffic"]
    c = snap["content"]
    s = snap["system"]
    d = snap["db_stats"]
    ts = html.escape(str(snap["generated_at"]))

    if p == 1:
        text = (
            f"📊 <b>Traffic &amp; Usage Dashboard</b>  <i>(Page 1/{TRAFFIC_TOTAL_PAGES} · Overview)</i>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🤖 <b>Bot Users (Registered):</b> <code>{u['bot_total']:,}</code>\n"
            f"  ├ Active (30d): <code>{u['bot_active']:,}</code>\n"
            f"  └ Inactive (30d): <code>{u['bot_inactive']:,}</code>\n"
            f"📦 <b>FileStore Bot Users:</b> <code>{u['filestore_total']:,}</code>\n"
            f"📱 <b>Application Users:</b> <code>{u['app_total']:,}</code>\n"
            f"🌐 <b>Website Visitors (Unique):</b> <code>{u['web_visitors_total']:,}</code>\n"
            f"👁 <b>Total Page Views:</b> <code>{t['all_time']['page_views']:,}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🔗 <b>Deduplicated Users (Registered):</b> <code>{u['dedup_registered']:,}</code>\n"
            f"🌍 <b>Est. Cross-Platform Unique:</b> <code>{u['cross_platform_unique']:,}</code>\n"
            f"🎬 <b>Indexed Files:</b> <code>{c['files']:,}</code> · <b>Pages:</b> <code>{c['catalog_pages']:,}</code>\n"
            f"▶ <b>Total Playback Views:</b> <code>{c['playback_views']:,}</code>\n"
            f"🕒 <i>Updated: {ts}</i>"
        )
    elif p == 2:
        dy, wk, mo = t["daily"], t["weekly"], t["monthly"]
        all_bw = t["all_time"]["stream_bytes"] + t["all_time"]["download_bytes"]
        text = (
            f"📈 <b>Traffic &amp; Bandwidth Trends</b>  <i>(Page 2/{TRAFFIC_TOTAL_PAGES} · Traffic)</i>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"<b>Daily (Today)</b>\n"
            f"  • Visitors: <code>{dy['visitors']:,}</code> · Views: <code>{dy['page_views']:,}</code>\n"
            f"  • Streams: <code>{dy['stream_requests']:,}</code> · Downloads: <code>{dy['download_requests']:,}</code>\n"
            f"  • Bandwidth: <code>{_format_bytes(dy['stream_bytes'] + dy['download_bytes'])}</code>\n\n"
            f"<b>Weekly (Last 7 Days)</b>\n"
            f"  • Visitors: <code>{wk['visitors']:,}</code> · Views: <code>{wk['page_views']:,}</code>\n"
            f"  • Streams: <code>{wk['stream_requests']:,}</code> · Downloads: <code>{wk['download_requests']:,}</code>\n"
            f"  • Bandwidth: <code>{_format_bytes(wk['stream_bytes'] + wk['download_bytes'])}</code>\n\n"
            f"<b>Monthly (Last 30 Days)</b>\n"
            f"  • Visitors: <code>{mo['visitors']:,}</code> · Views: <code>{mo['page_views']:,}</code>\n"
            f"  • Streams: <code>{mo['stream_requests']:,}</code> · Downloads: <code>{mo['download_requests']:,}</code>\n"
            f"  • Bandwidth: <code>{_format_bytes(mo['stream_bytes'] + mo['download_bytes'])}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"📡 <b>All-Time Tracked Bandwidth:</b> <code>{_format_bytes(all_bw)}</code>\n"
            f"  ├ Stream: <code>{_format_bytes(t['all_time']['stream_bytes'])}</code>\n"
            f"  └ Download: <code>{_format_bytes(t['all_time']['download_bytes'])}</code>\n"
            f"🕒 <i>Updated: {ts}</i>"
        )
    elif p == 3:
        text = (
            f"🖥 <b>Server Resources &amp; Load</b>  <i>(Page 3/{TRAFFIC_TOTAL_PAGES} · System)</i>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"⚙️ <b>CPU Usage:</b> <code>{s['cpu_percent']:.1f}%</code> ({s['cpu_count']} cores)\n"
            f"📊 <b>Load Avg:</b> <code>{s['load_avg'][0]:.2f}, {s['load_avg'][1]:.2f}, {s['load_avg'][2]:.2f}</code>\n"
            f"🧠 <b>RAM Usage:</b> <code>{_format_bytes(s['ram_used'])}</code> / <code>{_format_bytes(s['ram_total'])}</code> (<code>{s['ram_percent']:.1f}%</code>)\n"
            f"🧩 <b>Process RSS:</b> <code>{_format_bytes(s['process_rss'])}</code>\n"
            f"💾 <b>Disk Usage:</b> <code>{_format_bytes(s['disk_used'])}</code> / <code>{_format_bytes(s['disk_total'])}</code> (<code>{s['disk_percent']:.1f}%</code>)\n"
            f"🌐 <b>Network RX:</b> <code>{_format_bytes(s['net_rx_bytes'])}</code>\n"
            f"📤 <b>Network TX:</b> <code>{_format_bytes(s['net_tx_bytes'])}</code>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🤖 <b>Active TG Clients:</b> <code>{c['active_clients']}</code>\n"
            f"⬇️ <b>Server Downloads:</b> <code>{c['active_server_downloads']}</code> active · <code>{c['completed_server_downloads']}</code> done\n"
            f"⏱ <b>Process Uptime:</b> <code>{_format_uptime(s['uptime_sec'])}</code>\n"
            f"🕒 <i>Updated: {ts}</i>"
        )
    else:
        if d.get("error"):
            db_body = f"⚠️ <i>Could not read dbStats: {html.escape(str(d['error']))}</i>"
        else:
            db_body = (
                f"🗄 <b>Database:</b> <code>{html.escape(str(d.get('db_name') or 'MongoDB'))}</code>\n"
                f"📚 <b>Collections:</b> <code>{d.get('collections', 0):,}</code>\n"
                f"📄 <b>Documents:</b> <code>{d.get('objects', 0):,}</code>\n"
                f"📇 <b>Indexes:</b> <code>{d.get('indexes', 0):,}</code>\n"
                f"💾 <b>Data Size:</b> <code>{_format_bytes(d.get('data_size', 0))}</code>\n"
                f"📦 <b>Storage Size:</b> <code>{_format_bytes(d.get('storage_size', 0))}</code>\n"
                f"⚡ <b>Index Size:</b> <code>{_format_bytes(d.get('index_size', 0))}</code>"
            )
        text = (
            f"🗃 <b>Database Statistics</b>  <i>(Page 4/{TRAFFIC_TOTAL_PAGES} · Database)</i>\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"{db_body}\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"🎬 <b>Files Docs:</b> <code>{c['files']:,}</code>\n"
            f"🗂 <b>Catalog Pages:</b> <code>{c['catalog_pages']:,}</code>\n"
            f"👥 <b>Users Docs:</b> <code>{u['bot_total']:,}</code>\n"
            f"🕒 <i>Updated: {ts}</i>"
        )
    return text, p
