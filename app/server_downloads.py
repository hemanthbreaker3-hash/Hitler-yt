"""Secure, resumable server-side download manager with automatic post-transfer cleanup.

Workflow:
1. Client POSTs /api/server-download/start with {short_code}.
2. Server downloads the media into an isolated temporary job directory:
   TEMP_DIR/<job_id>/<sanitized_filename>.part -> <sanitized_filename>
   (NEVER modifies or deletes the original source file.)
3. Client polls GET /api/server-download/status/<job_id> (authorized by owner token).
4. Once status == "ready", client triggers native browser save via
   GET /api/server-download/file/<job_id> (supports RFC 7233 Byte Ranges, resumable).
5. After verified transfer, client POSTs /api/server-download/confirm/<job_id>.
   Server deletes ONLY the temporary job directory.
6. If download fails or is interrupted, the temporary file is retained until the
   background cleanup task safely removes expired jobs.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import os
import secrets
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from starlette.background import BackgroundTask

from app.analytics import record_download_request
from app.security import (
    is_https_request,
    safe_resolve_within,
    sanitize_filename,
    sign_download_token,
    validate_external_media_url,
    validate_job_id,
    validate_short_code,
    verify_download_token,
)

logger = logging.getLogger(__name__)

# Temporary storage strictly isolated from application files
TEMP_DOWNLOAD_DIR = Path(
    os.environ.get("SERVER_DOWNLOAD_TEMP_DIR", "/tmp/tg_media_server_downloads")
).resolve()

_MAX_CONCURRENT_JOBS = max(1, int(os.environ.get("SERVER_DOWNLOAD_MAX_CONCURRENT", "4")))
_READY_TTL_SECONDS = max(300, int(os.environ.get("SERVER_DOWNLOAD_READY_TTL", str(6 * 3600))))
_FAILED_TTL_SECONDS = max(600, int(os.environ.get("SERVER_DOWNLOAD_FAILED_TTL", str(24 * 3600))))
_TOKEN_TTL_SECONDS = max(_READY_TTL_SECONDS, 12 * 3600)
_TRANSFER_CHUNK = 1024 * 1024  # 1 MiB chunks

_DOWNLOAD_SEM = asyncio.Semaphore(_MAX_CONCURRENT_JOBS)
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = asyncio.Lock()
_CLEANUP_TASK: asyncio.Task | None = None
_ACTIVE_TASKS: set[asyncio.Task] = set()
_JOB_TASKS: dict[str, asyncio.Task] = {}
_JOB_CTRL: dict[str, dict[str, Any]] = {}


def _get_or_init_ctrl(job_id: str) -> dict[str, Any]:
    ctrl = _JOB_CTRL.get(job_id)
    if ctrl is None:
        ev = asyncio.Event()
        ev.set()
        ctrl = {"paused": False, "cancelled": False, "pause_event": ev}
        _JOB_CTRL[job_id] = ctrl
    return ctrl

COOKIE_OWNER_NAME = "sdl_owner"


def _ensure_base_dir() -> Path:
    TEMP_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return TEMP_DOWNLOAD_DIR


def _now_ts() -> float:
    return time.time()


def _get_or_create_owner_id(request: Request) -> tuple[str, bool]:
    existing = (request.cookies.get(COOKIE_OWNER_NAME) or "").strip()
    if existing and len(existing) >= 16 and len(existing) <= 96:
        return existing, False
    return secrets.token_hex(20), True


def _extract_token(request: Request) -> str:
    tok = (
        request.headers.get("x-dl-token")
        or request.query_params.get("token")
        or request.cookies.get("sdl_tok")
        or ""
    ).strip()
    return tok


def _public_job_view(job: dict[str, Any]) -> dict[str, Any]:
    total = int(job.get("total_bytes") or 0)
    downloaded = int(job.get("bytes_downloaded") or 0)
    elapsed = max(0.001, _now_ts() - float(job.get("started_at") or _now_ts()))
    speed = float(job.get("speed_bps") or (downloaded / elapsed if job.get("status") == "downloading" else 0.0))
    progress = 100.0 if job.get("status") in ("ready", "transferring", "completed") else (
        min(99.9, (downloaded / total) * 100.0) if total > 0 else 0.0
    )
    eta = int((total - downloaded) / speed) if (total > downloaded and speed > 100) else None
    return {
        "job_id": job["job_id"],
        "short_code": job.get("short_code"),
        "filename": job.get("filename"),
        "status": job.get("status"),
        "paused": job.get("status") == "paused",
        "bytes_downloaded": downloaded,
        "total_bytes": total,
        "progress": round(progress, 1),
        "speed_bps": int(speed),
        "eta_sec": eta,
        "sha256": job.get("sha256") or "",
        "error": job.get("error") or "",
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "expires_at": job.get("expires_at"),
        "file_url": f"/api/server-download/file/{job['job_id']}" if job.get("status") in ("ready", "transferring") else "",
    }


async def _persist_job(db, job: dict[str, Any]) -> None:
    if db is None:
        return
    try:
        doc = {k: v for k, v in job.items() if k not in ("_temp_path",)}
        doc["updated_at_dt"] = datetime.now(timezone.utc)
        await db.server_downloads.update_one(
            {"job_id": job["job_id"]},
            {"$set": doc},
            upsert=True,
        )
    except Exception as exc:
        logger.debug("Failed to persist server download job %s: %s", job.get("job_id"), exc)


def _delete_job_dir(job_id: str) -> bool:
    """Safely remove ONLY TEMP_DOWNLOAD_DIR/<job_id>."""
    try:
        _ensure_base_dir()
        job_dir = safe_resolve_within(TEMP_DOWNLOAD_DIR, job_id)
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
            return True
    except Exception as exc:
        logger.warning("Safe cleanup failed for job=%s: %s", job_id, exc)
    return False


async def _get_authorized_job(db, request: Request, job_id: str) -> dict[str, Any]:
    jid = validate_job_id(job_id)
    async with _JOBS_LOCK:
        job = _JOBS.get(jid)
    if job is None and db is not None:
        doc = await db.server_downloads.find_one({"job_id": jid})
        if doc:
            doc.pop("_id", None)
            async with _JOBS_LOCK:
                _JOBS[jid] = doc
            job = doc
    if not job:
        raise HTTPException(status_code=404, detail="Download job not found or expired")

    owner_id = str(job.get("owner_id") or "")
    token = _extract_token(request)
    cookie_owner = (request.cookies.get(COOKIE_OWNER_NAME) or "").strip()

    token_ok = bool(token) and verify_download_token(jid, owner_id, token)
    cookie_ok = bool(cookie_owner) and owner_id and (cookie_owner == owner_id)
    if not (token_ok or cookie_ok):
        raise HTTPException(status_code=403, detail="Unauthorized access to this download job")
    return job


def _parse_single_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse RFC 7233 single byte range. Returns (start, end) or None for full file."""
    if not range_header or not range_header.strip().lower().startswith("bytes="):
        return None
    spec = range_header.strip()[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    s_part, e_part = spec.split("-", 1)
    s_part, e_part = s_part.strip(), e_part.strip()
    if s_part == "" and e_part == "":
        return None
    if s_part == "":
        suffix = int(e_part)
        if suffix <= 0:
            raise ValueError("Invalid suffix range")
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(s_part)
        end = int(e_part) if e_part != "" else file_size - 1
    if start < 0 or start >= file_size or end < start:
        raise ValueError("Range not satisfiable")
    end = min(end, file_size - 1)
    return start, end


async def _run_download_job(
    *,
    db,
    job: dict[str, Any],
    file_data: dict[str, Any],
    clients: list[Any],
    bot_client: Any,
    chunk_size: int,
) -> None:
    jid = job["job_id"]
    _ensure_base_dir()
    job_dir = safe_resolve_within(TEMP_DOWNLOAD_DIR, jid)
    job_dir.mkdir(parents=True, exist_ok=True)
    safe_name = job["filename"]
    part_path = safe_resolve_within(TEMP_DOWNLOAD_DIR, jid, f"{safe_name}.part")
    final_path = safe_resolve_within(TEMP_DOWNLOAD_DIR, jid, safe_name)

    ctrl = _get_or_init_ctrl(jid)
    hasher = hashlib.sha256()
    downloaded = 0
    started = _now_ts()
    paused_total = 0.0

    async def _check_ctrl() -> None:
        nonlocal paused_total
        if ctrl["cancelled"]:
            raise asyncio.CancelledError("Cancelled by user")
        if ctrl["paused"]:
            p_start = _now_ts()
            job["status"] = "paused"
            job["speed_bps"] = 0.0
            job["updated_at"] = p_start
            await _persist_job(db, job)
            await ctrl["pause_event"].wait()
            paused_total += max(0.0, _now_ts() - p_start)
            if ctrl["cancelled"]:
                raise asyncio.CancelledError("Cancelled by user")
            job["status"] = "downloading"
            job["updated_at"] = _now_ts()
            await _persist_job(db, job)

    async with _DOWNLOAD_SEM:
        job["status"] = "downloading"
        job["started_at"] = started
        job["updated_at"] = started
        await _persist_job(db, job)

        last_persist = started
        try:
            ext_url = (file_data.get("external_url") or "").strip()
            if ext_url:
                import re as _re
                from urllib.parse import urljoin as _urljoin, urlparse as _urlparse

                safe_url = validate_external_media_url(ext_url)
                _parsed_src = _urlparse(safe_url)
                _req_headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                    "Accept": "*/*",
                    "Referer": f"{_parsed_src.scheme}://{_parsed_src.netloc}/",
                }
                _timeout = httpx.Timeout(connect=25.0, read=120.0, write=60.0, pool=30.0)
                async with httpx.AsyncClient(follow_redirects=True, timeout=_timeout, headers=_req_headers) as hclient:
                    async def _resolve_if_html(target_u: str) -> str:
                        async with hclient.stream("GET", target_u) as probe_resp:
                            if probe_resp.status_code >= 400:
                                raise RuntimeError(f"Source returned HTTP {probe_resp.status_code}")
                            ctype = (probe_resp.headers.get("content-type") or "").lower()
                            if "text/html" not in ctype:
                                return str(probe_resp.url)
                            body = (await probe_resp.aread()).decode("utf-8", errors="ignore")
                            base_u = str(probe_resp.url)
                            # Try common direct media URL patterns inside FileStream / watch HTML pages
                            patterns = [
                                r'<source[^>]+src=["\']([^"\']+)["\']',
                                r'<video[^>]+src=["\']([^"\']+)["\']',
                                r'property=["\']og:video["\'][^>]+content=["\']([^"\']+)["\']',
                                r'href=["\']([^"\']*(?:/dl/|download=|hash=)[^"\']*)["\']',
                                r'["\'](https?://[^"\']+(?:\.mp4|\.mkv|\.webm|\.m3u8|\?hash=)[^"\']*)["\']',
                            ]
                            for pat in patterns:
                                for m in _re.finditer(pat, body, _re.I):
                                    cand = _urljoin(base_u, m.group(1).strip())
                                    if "/watch/" in cand and not any(k in cand.lower() for k in (".mp4", ".mkv", ".webm", "/dl/")):
                                        continue
                                    try:
                                        return validate_external_media_url(cand)
                                    except Exception:
                                        continue
                            # Fallback rewrite: /watch/<id>/?hash=... -> /dl/<id>/?hash=... or /<id>/?hash=...
                            if "/watch/" in base_u:
                                for alt in (base_u.replace("/watch/", "/dl/", 1), base_u.replace("/watch/", "/", 1)):
                                    try:
                                        alt_safe = validate_external_media_url(alt)
                                        r_chk = await hclient.head(alt_safe)
                                        if r_chk.status_code < 400 and "text/html" not in (r_chk.headers.get("content-type") or "").lower():
                                            return str(r_chk.url)
                                    except Exception:
                                        continue
                            raise RuntimeError("Source URL returned an HTML page instead of a downloadable media file")

                    media_url = await _resolve_if_html(safe_url)
                    async with hclient.stream("GET", media_url) as resp:
                        if resp.status_code >= 400:
                            raise RuntimeError(f"Source returned HTTP {resp.status_code}")
                        cl = resp.headers.get("content-length")
                        if cl and cl.isdigit():
                            job["total_bytes"] = int(cl)
                        with open(part_path, "wb") as out_f:
                            async for chunk in resp.aiter_bytes(chunk_size=_TRANSFER_CHUNK):
                                await _check_ctrl()
                                if not chunk:
                                    continue
                                out_f.write(chunk)
                                hasher.update(chunk)
                                downloaded += len(chunk)
                                now = _now_ts()
                                job["bytes_downloaded"] = downloaded
                                job["speed_bps"] = downloaded / max(0.05, now - started - paused_total)
                                job["updated_at"] = now
                                if now - last_persist >= 1.5:
                                    last_persist = now
                                    await _persist_job(db, job)
            else:
                from app.streamer.engine import _acquire_media_target, media_streamer

                primary_client, primary_target, pairs = await _acquire_media_target(
                    clients=clients,
                    chat_id=file_data.get("chat_id"),
                    message_id=file_data.get("message_id"),
                    file_id=file_data.get("file_id"),
                    storage_chat_id=file_data.get("storage_chat_id"),
                    storage_message_id=file_data.get("storage_message_id"),
                    bot_client=bot_client,
                )
                total_size = int(file_data.get("file_size") or getattr(primary_target, "file_size", 0) or 0)
                if total_size <= 0:
                    raise RuntimeError("Unknown media file size")
                job["total_bytes"] = total_size
                # Stream from Telegram client pool into temp .part file
                tg_iter = media_streamer(
                    primary_client=primary_client,
                    primary_target=primary_target,
                    start=0,
                    end=total_size - 1,
                    pairs=pairs,
                    is_download=True,
                )
                with open(part_path, "wb") as out_f:
                    async for chunk in tg_iter:
                        await _check_ctrl()
                        if not chunk:
                            continue
                        out_f.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        now = _now_ts()
                        job["bytes_downloaded"] = downloaded
                        job["speed_bps"] = downloaded / max(0.05, now - started - paused_total)
                        job["updated_at"] = now
                        if now - last_persist >= 1.5:
                            last_persist = now
                            await _persist_job(db, job)

            if downloaded <= 0:
                raise RuntimeError("Downloaded file is empty")

            # Verify expected size when known
            expected = int(job.get("total_bytes") or 0)
            if expected > 0 and downloaded < expected:
                raise RuntimeError(f"Incomplete download: {downloaded}/{expected} bytes")

            os.replace(part_path, final_path)
            now = _now_ts()
            job["status"] = "ready"
            job["total_bytes"] = downloaded
            job["bytes_downloaded"] = downloaded
            job["sha256"] = hasher.hexdigest()
            job["temp_file_path"] = str(final_path)
            job["updated_at"] = now
            job["expires_at"] = now + _READY_TTL_SECONDS
            await _persist_job(db, job)
            logger.info("Server download ready: job=%s file=%s bytes=%d", jid, safe_name, downloaded)
        except asyncio.CancelledError:
            _delete_job_dir(jid)
            now = _now_ts()
            job["status"] = "cancelled"
            job["speed_bps"] = 0.0
            job["temp_deleted"] = True
            job["updated_at"] = now
            await _persist_job(db, job)
            logger.info("Server download cancelled & temp cleaned: job=%s", jid)
        except Exception as exc:
            # IMPORTANT: Retain the temporary .part file on failure/interruption for safe later cleanup
            now = _now_ts()
            job["status"] = "failed"
            job["error"] = f"{type(exc).__name__}: {exc}"[:300]
            job["updated_at"] = now
            job["expires_at"] = now + _FAILED_TTL_SECONDS
            await _persist_job(db, job)
            logger.warning("Server download failed (temp retained until cleanup): job=%s err=%s", jid, exc)


async def start_server_download(
    *,
    request: Request,
    db,
    short_code: str,
    file_data: dict[str, Any],
    clients: list[Any],
    bot_client: Any,
    chunk_size: int = 1024 * 1024,
) -> Response:
    code = validate_short_code(short_code)
    owner_id, is_new_owner = _get_or_create_owner_id(request)
    job_id = secrets.token_hex(16)
    now = _now_ts()
    exp = int(now + _TOKEN_TTL_SECONDS)
    filename = sanitize_filename(file_data.get("filename") or f"{code}.mp4", fallback=f"{code}.mp4")
    mime_type = str(file_data.get("mime_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream")

    token = sign_download_token(job_id, owner_id, exp)
    job: dict[str, Any] = {
        "job_id": job_id,
        "owner_id": owner_id,
        "short_code": code,
        "filename": filename,
        "mime_type": mime_type,
        "status": "queued",
        "bytes_downloaded": 0,
        "total_bytes": int(file_data.get("file_size") or 0),
        "speed_bps": 0.0,
        "sha256": "",
        "error": "",
        "created_at": now,
        "started_at": now,
        "updated_at": now,
        "expires_at": now + _FAILED_TTL_SECONDS,
    }

    async with _JOBS_LOCK:
        _JOBS[job_id] = job
    await _persist_job(db, job)

    task = asyncio.create_task(
        _run_download_job(
            db=db,
            job=job,
            file_data=file_data,
            clients=clients,
            bot_client=bot_client,
            chunk_size=chunk_size,
        )
    )
    _get_or_init_ctrl(job_id)
    _JOB_TASKS[job_id] = task
    _ACTIVE_TASKS.add(task)
    def _cleanup_task(t, _jid=job_id):
        _ACTIVE_TASKS.discard(t)
        _JOB_TASKS.pop(_jid, None)
        _JOB_CTRL.pop(_jid, None)
    task.add_done_callback(_cleanup_task)

    from fastapi.responses import JSONResponse

    payload = _public_job_view(job)
    payload["token"] = token
    resp = JSONResponse(payload, status_code=202)
    secure_cookie = is_https_request(request)
    if is_new_owner:
        resp.set_cookie(
            COOKIE_OWNER_NAME,
            owner_id,
            max_age=_TOKEN_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            secure=secure_cookie,
        )
    resp.set_cookie(
        "sdl_tok",
        token,
        max_age=_TOKEN_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=secure_cookie,
    )
    return resp


async def get_server_download_status(db, request: Request, job_id: str) -> dict[str, Any]:
    job = await _get_authorized_job(db, request, job_id)
    return _public_job_view(job)


async def pause_server_download(db, request: Request, job_id: str) -> dict[str, Any]:
    job = await _get_authorized_job(db, request, job_id)
    st = job.get("status")
    if st not in ("queued", "downloading"):
        return _public_job_view(job)
    ctrl = _get_or_init_ctrl(job["job_id"])
    ctrl["paused"] = True
    ctrl["pause_event"].clear()
    job["status"] = "paused"
    job["speed_bps"] = 0.0
    job["updated_at"] = _now_ts()
    await _persist_job(db, job)
    return _public_job_view(job)


async def resume_server_download(db, request: Request, job_id: str) -> dict[str, Any]:
    job = await _get_authorized_job(db, request, job_id)
    if job.get("status") != "paused":
        return _public_job_view(job)
    ctrl = _get_or_init_ctrl(job["job_id"])
    ctrl["paused"] = False
    ctrl["pause_event"].set()
    job["status"] = "downloading"
    job["updated_at"] = _now_ts()
    await _persist_job(db, job)
    return _public_job_view(job)


async def cancel_server_download(db, request: Request, job_id: str) -> dict[str, Any]:
    job = await _get_authorized_job(db, request, job_id)
    jid = job["job_id"]
    if job.get("status") in ("completed", "cancelled"):
        return _public_job_view(job)
    ctrl = _get_or_init_ctrl(jid)
    ctrl["cancelled"] = True
    ctrl["paused"] = False
    ctrl["pause_event"].set()
    task = _JOB_TASKS.get(jid)
    if task and not task.done():
        task.cancel()
    else:
        _delete_job_dir(jid)
    job["status"] = "cancelled"
    job["speed_bps"] = 0.0
    job["temp_deleted"] = True
    job["updated_at"] = _now_ts()
    await _persist_job(db, job)
    return _public_job_view(job)


async def serve_server_download_file(db, request: Request, job_id: str) -> Response:
    job = await _get_authorized_job(db, request, job_id)
    if job.get("status") not in ("ready", "transferring"):
        raise HTTPException(status_code=409, detail=f"Download not ready (status={job.get('status')})")

    _ensure_base_dir()
    file_path = safe_resolve_within(TEMP_DOWNLOAD_DIR, job["job_id"], job["filename"])
    if not file_path.is_file():
        raise HTTPException(status_code=410, detail="Temporary download file is no longer available")

    stat = file_path.stat()
    file_size = stat.st_size
    if file_size <= 0:
        raise HTTPException(status_code=410, detail="Temporary file is empty")

    etag = f'"{hashlib.md5(f"{file_size}-{int(stat.st_mtime)}".encode()).hexdigest()}"'
    range_header = request.headers.get("range") or ""
    if_range = request.headers.get("if-range") or ""
    use_range = bool(range_header) and (not if_range or if_range == etag)

    try:
        parsed_range = _parse_single_range(range_header, file_size) if use_range else None
    except ValueError:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes"},
        )

    if parsed_range is not None:
        start, end = parsed_range
        status_code = 206
    else:
        start, end = 0, file_size - 1
        status_code = 200

    content_length = end - start + 1
    safe_name = job["filename"].replace('"', "'")
    headers = {
        "Content-Type": job.get("mime_type") or "application/octet-stream",
        "Content-Disposition": f'attachment; filename="{safe_name}"',
        "Content-Length": str(content_length),
        "Accept-Ranges": "bytes",
        "ETag": etag,
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    job["status"] = "transferring"
    job["updated_at"] = _now_ts()
    await _persist_job(db, job)

    if request.method == "HEAD":
        return Response(status_code=status_code, headers=headers)

    bytes_sent = 0

    async def _file_iter() -> AsyncIterator[bytes]:
        nonlocal bytes_sent
        remaining = content_length
        with open(file_path, "rb") as fh:
            fh.seek(start)
            while remaining > 0:
                to_read = min(_TRANSFER_CHUNK, remaining)
                chunk = fh.read(to_read)
                if not chunk:
                    break
                remaining -= len(chunk)
                bytes_sent += len(chunk)
                yield chunk

    async def _on_done() -> None:
        record_download_request(bytes_sent=bytes_sent)
        if bytes_sent >= content_length and status_code == 200:
            job["last_full_transfer_at"] = _now_ts()
            await _persist_job(db, job)

    return StreamingResponse(
        _file_iter(),
        status_code=status_code,
        headers=headers,
        media_type=headers["Content-Type"],
        background=BackgroundTask(_on_done),
    )


async def confirm_server_download(db, request: Request, job_id: str) -> dict[str, Any]:
    """Confirm transfer succeeded and safely delete ONLY the temporary server-side copy."""
    job = await _get_authorized_job(db, request, job_id)
    if job.get("status") == "completed":
        return {"ok": True, "status": "completed", "temp_deleted": True}
    if job.get("status") not in ("ready", "transferring"):
        return {
            "ok": False,
            "status": job.get("status"),
            "temp_deleted": False,
            "detail": "Transfer not in a confirmable state; temporary file retained for safe cleanup.",
        }

    deleted = _delete_job_dir(job["job_id"])
    now = _now_ts()
    job["status"] = "completed"
    job["temp_deleted"] = deleted
    job["completed_at"] = now
    job["updated_at"] = now
    await _persist_job(db, job)
    logger.info("Server download confirmed & temp deleted=%s: job=%s", deleted, job["job_id"])
    return {
        "ok": True,
        "status": "completed",
        "temp_deleted": deleted,
        "message": "Download verified and temporary server copy cleaned up.",
    }


async def cleanup_expired_server_downloads(db=None) -> int:
    """Safely delete expired temporary download directories without touching source media."""
    now = _now_ts()
    removed = 0
    _ensure_base_dir()

    expired_ids: list[str] = []
    async with _JOBS_LOCK:
        for jid, job in list(_JOBS.items()):
            exp = float(job.get("expires_at") or 0)
            st = job.get("status")
            if st == "completed" or (st in ("failed", "ready", "transferring") and exp > 0 and now >= exp):
                expired_ids.append(jid)

    for jid in expired_ids:
        if _delete_job_dir(jid):
            removed += 1
        async with _JOBS_LOCK:
            job = _JOBS.pop(jid, None)
        if job and db is not None and job.get("status") != "completed":
            job["status"] = "expired"
            job["updated_at"] = now
            await _persist_job(db, job)

    # Also sweep orphaned temp directories older than _FAILED_TTL_SECONDS
    try:
        for entry in TEMP_DOWNLOAD_DIR.iterdir():
            if not entry.is_dir():
                continue
            age = now - entry.stat().st_mtime
            if age > _FAILED_TTL_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
    except Exception as exc:
        logger.debug("Orphan temp sweep error: %s", exc)

    if removed:
        logger.info("Server download cleanup removed %d expired temp dirs", removed)
    return removed


async def _cleanup_loop(db, interval_sec: float = 900.0) -> None:
    while True:
        try:
            await asyncio.sleep(interval_sec)
            await cleanup_expired_server_downloads(db)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("server_download cleanup loop error: %s", exc)


def start_server_download_cleanup(db) -> None:
    global _CLEANUP_TASK
    if _CLEANUP_TASK is None or _CLEANUP_TASK.done():
        _CLEANUP_TASK = asyncio.create_task(_cleanup_loop(db))


async def stop_server_download_cleanup() -> None:
    global _CLEANUP_TASK
    if _CLEANUP_TASK and not _CLEANUP_TASK.done():
        _CLEANUP_TASK.cancel()
        try:
            await _CLEANUP_TASK
        except asyncio.CancelledError:
            pass
    _CLEANUP_TASK = None
