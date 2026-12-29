"""On-demand Virtual-VOD HLS (.m3u8 + 4s GOP-safe MPEG-TS segments) with RAM + disk LRU cache, sequential prewarm, and Cloudflare CDN headers."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import Dict

logger = logging.getLogger(__name__)

HLS_SEG_DUR = 4.0
HLS_CACHE_DIR = Path("/tmp/hitler_hls_cache")
HLS_CACHE_MAX_BYTES = 450 * 1024 * 1024  # 450 MiB strict disk cap so VPS disk never fills up
HLS_RAM_MAX_BYTES = 128 * 1024 * 1024    # 128 MiB hot RAM segment cache for <1ms instant replay/seeks

_SEG_LOCKS: Dict[str, asyncio.Lock] = {}
_PREWARM_INFLIGHT: set[str] = set()
_LAST_PRUNE_TS = 0.0

# Hot RAM caches (checked first before disk or FFmpeg)
_HLS_RAM_CACHE: OrderedDict[str, bytes] = OrderedDict()
_HLS_RAM_BYTES = 0
_HLS_DUR_CACHE: OrderedDict[str, float] = OrderedDict()

# Concurrency guards: foreground playback gets priority (up to 2 builds); background prewarm runs 1 at a time
_FG_BUILD_SEM = asyncio.Semaphore(2)
_BG_BUILD_SEM = asyncio.Semaphore(1)


def get_cached_hls_duration(short_code: str) -> float:
    val = _HLS_DUR_CACHE.get(short_code)
    if val and val > 0.5:
        _HLS_DUR_CACHE.move_to_end(short_code)
        return val
    return 0.0


def set_cached_hls_duration(short_code: str, duration: float) -> None:
    dur = float(duration or 0.0)
    if not short_code or dur <= 0.5:
        return
    _HLS_DUR_CACHE[short_code] = dur
    _HLS_DUR_CACHE.move_to_end(short_code)
    while len(_HLS_DUR_CACHE) > 4096:
        _HLS_DUR_CACHE.popitem(last=False)


def _ram_get(key: str) -> bytes | None:
    data = _HLS_RAM_CACHE.get(key)
    if data is not None:
        _HLS_RAM_CACHE.move_to_end(key)
    return data


def _ram_put(key: str, data: bytes) -> None:
    global _HLS_RAM_BYTES
    if not data or len(data) > 24 * 1024 * 1024:
        return
    old = _HLS_RAM_CACHE.pop(key, None)
    if old is not None:
        _HLS_RAM_BYTES = max(0, _HLS_RAM_BYTES - len(old))
    _HLS_RAM_CACHE[key] = data
    _HLS_RAM_BYTES += len(data)
    while _HLS_RAM_BYTES > HLS_RAM_MAX_BYTES and _HLS_RAM_CACHE:
        _, evicted = _HLS_RAM_CACHE.popitem(last=False)
        _HLS_RAM_BYTES = max(0, _HLS_RAM_BYTES - len(evicted))


def _get_lock(key: str) -> asyncio.Lock:
    if len(_SEG_LOCKS) > 4096:
        for k in list(_SEG_LOCKS.keys()):
            if not _SEG_LOCKS[k].locked():
                _SEG_LOCKS.pop(k, None)
    lock = _SEG_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _SEG_LOCKS[key] = lock
    return lock


def _prune_hls_cache() -> None:
    """Keep /tmp/hitler_hls_cache under HLS_CACHE_MAX_BYTES by evicting oldest segments."""
    global _LAST_PRUNE_TS
    now = time.monotonic()
    if now - _LAST_PRUNE_TS < 30.0:
        return
    _LAST_PRUNE_TS = now
    try:
        if not HLS_CACHE_DIR.exists():
            return
        files = []
        total = 0
        for p in HLS_CACHE_DIR.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
                total += st.st_size
                files.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
        if total <= HLS_CACHE_MAX_BYTES:
            return
        files.sort(key=lambda x: x[0])
        target = int(HLS_CACHE_MAX_BYTES * 0.72)
        for _, sz, p in files:
            if total <= target:
                break
            try:
                p.unlink(missing_ok=True)
                total -= sz
            except OSError:
                pass
    except Exception:
        pass


def build_hls_playlist(
    short_code: str,
    audio_idx: int,
    duration: float,
    query_str: str = "",
) -> str:
    """Build a complete RFC 8216 VOD .m3u8 playlist with exact full duration for instant 0-100% seeking."""
    dur = max(HLS_SEG_DUR, float(duration or 0.0))
    total_segs = max(1, int(math.ceil(dur / HLS_SEG_DUR)))
    target_dur = int(math.ceil(HLS_SEG_DUR)) + 1
    qs = f"?{query_str.lstrip('?')}" if query_str else ""

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for idx in range(total_segs):
        start = idx * HLS_SEG_DUR
        seg_len = min(HLS_SEG_DUR, max(0.5, dur - start))
        lines.append(f"#EXTINF:{seg_len:.3f},")
        lines.append(f"seg_{idx}.ts{qs}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _seg_cache_path(short_code: str, audio_idx: int, seg_idx: int, force_v: int = 0, burn_sub: int = -1) -> Path:
    HLS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    sub_tag = f":sub{int(burn_sub)}" if int(burn_sub) >= 0 else ""
    digest = hashlib.sha256(f"{short_code}:v4:a{audio_idx}:fv{force_v}{sub_tag}:s{seg_idx}".encode("utf-8")).hexdigest()[:24]
    return HLS_CACHE_DIR / f"{digest}_{seg_idx}.ts"


async def _build_segment_file(
    cache_path: Path,
    src_url: str,
    audio_idx: int,
    seg_idx: int,
    seg_dur: float,
    fdoc: dict | None,
    force_v: int = 0,
    is_background: bool = False,
    burn_sub: int = -1,
) -> bytes | None:
    if not shutil.which("ffmpeg"):
        return None

    target_a = max(0, int(audio_idx))
    start_sec = seg_idx * HLS_SEG_DUR
    tmp_path = cache_path.with_suffix(".tmp.ts")

    # GOP-safe, frame-accurate, 100% browser/TV-universal 8-bit H.264 + stereo AAC-LC MPEG-TS segment.
    # -probesize 5M / -analyzeduration 3M handles MKVs with embedded anime fonts cleanly.
    # -sn -dn skips subtitle/font attachment streams so FFmpeg never stalls.
    # Exact continuous PTS via aresample=async=1:first_pts=0 + -output_ts_offset (zero drift, zero looping!).
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
        "-probesize", "5000000",
        "-analyzeduration", "3000000",
        "-err_detect", "ignore_err",
        "-fflags", "+genpts+discardcorrupt",
    ]
    if str(src_url).startswith(("http://", "https://")):
        cmd += ["-seekable", "1", "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2"]
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    cmd += [
        "-i", src_url,
        "-t", f"{max(0.5, seg_dur):.3f}",
    ]
    if int(burn_sub) >= 0:
        # Universal bitmap subtitle burn-in (PGS/VobSub/DVB) scaled cleanly onto 8-bit yuv420p video
        fc = (
            f"[0:v:0]scale=trunc(min(1280\,iw)/2)*2:-2,setsar=1[vbase];"
            f"[0:s:{int(burn_sub)}]scale=w=iw:h=ih[simg];"
            f"[vbase][simg]overlay=eof_action=pass:shortest=0,format=yuv420p[vout]"
        )
        cmd += ["-filter_complex", fc, "-map", "[vout]", "-map", f"0:a:{target_a}?", "-dn"]
    else:
        cmd += [
            "-map", "0:v:0?",
            "-map", f"0:a:{target_a}?",
            "-sn", "-dn",
            "-vf", "scale=trunc(min(1280\,iw)/2)*2:-2,setsar=1,format=yuv420p",
        ]
    cmd += [
        "-threads", "2",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.0",
        "-g", "48", "-sc_threshold", "0",
        "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "160k", "-ac", "2", "-ar", "48000",
        "-af", "aresample=async=1:first_pts=0",
        "-output_ts_offset", f"{start_sec:.3f}",
        "-muxdelay", "0", "-muxpreload", "0",
        "-max_muxing_queue_size", "2048",
        "-f", "mpegts",
        str(tmp_path),
    ]

    sem = _BG_BUILD_SEM if is_background else _FG_BUILD_SEM
    async with sem:
        # Re-check disk cache right after acquiring semaphore in case another task finished it
        if cache_path.exists() and cache_path.stat().st_size >= 188:
            data = cache_path.read_bytes()
            if data and data[0] == 0x47:
                _ram_put(cache_path.name, data)
                return data

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=55.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            tmp_path.unlink(missing_ok=True)
            logger.warning("HLS seg build timed out (%s) src=%s", cache_path.name, src_url)
            return None

        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 188:
            err_msg = (stderr or b"").decode("utf-8", errors="replace").strip()
            if err_msg:
                logger.warning("HLS seg build failed (%s): %s", cache_path.name, err_msg[:260])
            tmp_path.unlink(missing_ok=True)
            return None

        data = tmp_path.read_bytes()
        if not data or data[0] != 0x47:
            tmp_path.unlink(missing_ok=True)
            return None

        os.replace(tmp_path, cache_path)
        _ram_put(cache_path.name, data)
        _prune_hls_cache()
        return data


async def get_or_build_hls_segment(
    short_code: str,
    audio_idx: int,
    seg_idx: int,
    total_duration: float,
    src_url: str,
    fdoc: dict | None,
    force_v: int = 0,
    prewarm_next: bool = True,
    is_background: bool = False,
    burn_sub: int = -1,
) -> bytes | None:
    """Return cached 4s MPEG-TS segment (RAM -> Disk -> FFmpeg) with sequential lookahead prewarm."""
    cache_path = _seg_cache_path(short_code, audio_idx, seg_idx, force_v=force_v, burn_sub=burn_sub)
    key = cache_path.name

    # 1. Direct RAM hit (<1ms)
    data = _ram_get(key)

    # 2. Direct Disk hit (<2ms)
    if data is None and cache_path.exists() and cache_path.stat().st_size >= 188:
        try:
            os.utime(cache_path, None)
        except OSError:
            pass
        disk_bytes = cache_path.read_bytes()
        if disk_bytes and disk_bytes[0] == 0x47:
            _ram_put(key, disk_bytes)
            data = disk_bytes

    # 3. Single-flight FFmpeg build
    if data is None:
        lock = _get_lock(key)
        async with lock:
            data = _ram_get(key)
            if data is None and cache_path.exists() and cache_path.stat().st_size >= 188:
                disk_bytes = cache_path.read_bytes()
                if disk_bytes and disk_bytes[0] == 0x47:
                    _ram_put(key, disk_bytes)
                    data = disk_bytes
            if data is None:
                start = seg_idx * HLS_SEG_DUR
                seg_dur = min(HLS_SEG_DUR, max(0.5, float(total_duration or HLS_SEG_DUR) - start))
                data = await _build_segment_file(
                    cache_path=cache_path,
                    src_url=src_url,
                    audio_idx=audio_idx,
                    seg_idx=seg_idx,
                    seg_dur=seg_dur,
                    fdoc=fdoc,
                    force_v=force_v,
                    is_background=is_background,
                    burn_sub=burn_sub,
                )

    # 4. Sequential background prewarm of next 2 segments (never floods CPU with parallel encodes)
    if data and prewarm_next and total_duration > 0:
        max_segs = int(math.ceil(total_duration / HLS_SEG_DUR))
        chain_key = f"chain:{short_code}:{audio_idx}:{force_v}:{burn_sub}:{seg_idx}"
        if chain_key not in _PREWARM_INFLIGHT:
            _PREWARM_INFLIGHT.add(chain_key)

            async def _bg_chain() -> None:
                try:
                    for nxt in (seg_idx + 1, seg_idx + 2):
                        if nxt >= max_segs:
                            break
                        nxt_path = _seg_cache_path(short_code, audio_idx, nxt, force_v=force_v, burn_sub=burn_sub)
                        if _ram_get(nxt_path.name) is not None or (nxt_path.exists() and nxt_path.stat().st_size >= 188):
                            continue
                        await get_or_build_hls_segment(
                            short_code=short_code,
                            audio_idx=audio_idx,
                            seg_idx=nxt,
                            total_duration=total_duration,
                            src_url=src_url,
                            fdoc=fdoc,
                            force_v=force_v,
                            prewarm_next=False,
                            is_background=True,
                            burn_sub=burn_sub,
                        )
                except Exception:
                    pass
                finally:
                    _PREWARM_INFLIGHT.discard(chain_key)

            asyncio.create_task(_bg_chain())

    return data
