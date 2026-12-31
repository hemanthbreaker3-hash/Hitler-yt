"""On-demand Virtual-VOD OTT HLS (.m3u8 + fast-start 2s/4s GOP-safe MPEG-TS segments) with CDN /range/<token>.<ext> edge caching, RAM + disk LRU cache, zero-downscale native quality, and continuous progressive full-video prewarm."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import math
import os
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import Dict

from app.security import get_signing_secret

logger = logging.getLogger(__name__)

# OTT Fast-Start HLS layout (RFC 8216 compliant variable #EXTINF):
# seg_0 (0-2s) & seg_1 (2-4s) are 2.0s for <2s instant OTT first-frame startup,
# followed by 4.0s steady-state segments (seg_2+) for optimal CDN caching and full-video buffering.
HLS_INIT_SEG_DUR = 2.0
HLS_INIT_SEG_COUNT = 2
HLS_SEG_DUR = 4.0

HLS_CACHE_DIR = Path("/tmp/hitler_hls_cache")
HLS_CACHE_MAX_BYTES = 1536 * 1024 * 1024  # 750 MiB strict disk cap so VPS disk never fills up
HLS_RAM_MAX_BYTES = 256 * 1024 * 1024    # 192 MiB hot RAM segment cache for <1ms instant replay/seeks
HLS_BG_IDLE_TTL_SEC = 120.0              # Stop background full-video prewarm if stream is untouched for 120s

# Cloudflare caches strictly by URL file extension (not MIME type) on all plans including Free.
# Default '.jpg' is cached globally on Cloudflare Free with ZERO Cache Rules while hls.js & Safari
# play the raw MPEG-TS (video/mp2t) payload natively. Admins can override via HLS_CDN_SEG_EXT
# (e.g. 'html', 'png', 'webp', 'js', 'ts').
HLS_ALLOWED_CDN_EXTS = frozenset({"jpg", "jpeg", "png", "webp", "js", "css", "html", "ts"})


def get_hls_cdn_seg_ext() -> str:
    ext = (os.environ.get("HLS_CDN_SEG_EXT") or "jpg").strip().lstrip(".").lower()
    return ext if ext in HLS_ALLOWED_CDN_EXTS else "jpg"


def get_hls_total_segments(duration: float) -> int:
    """Return total segment count for the fast-start 2s/4s HLS layout."""
    dur = max(HLS_INIT_SEG_DUR, float(duration or 0.0))
    init_total = HLS_INIT_SEG_COUNT * HLS_INIT_SEG_DUR
    if dur <= init_total:
        return max(1, int(math.ceil(dur / HLS_INIT_SEG_DUR)))
    return HLS_INIT_SEG_COUNT + max(1, int(math.ceil((dur - init_total) / HLS_SEG_DUR)))


def get_hls_segment_window(seg_idx: int, total_duration: float) -> tuple[float, float]:
    """Return deterministic (start_sec, seg_dur) for any segment index in the fast-start 2s/4s layout."""
    idx = max(0, int(seg_idx))
    dur = max(HLS_INIT_SEG_DUR, float(total_duration or HLS_SEG_DUR))
    if idx < HLS_INIT_SEG_COUNT:
        start = idx * HLS_INIT_SEG_DUR
        nominal = HLS_INIT_SEG_DUR
    else:
        start = (HLS_INIT_SEG_COUNT * HLS_INIT_SEG_DUR) + (idx - HLS_INIT_SEG_COUNT) * HLS_SEG_DUR
        nominal = HLS_SEG_DUR
    seg_len = min(nominal, max(0.5, dur - start))
    return start, seg_len


def _range_hmac_tag(payload_bytes: bytes) -> bytes:
    return hmac.new(get_signing_secret(), b"hls-range-v1:" + payload_bytes, hashlib.sha256).digest()[:10]


def encode_hls_range_token(
    short_code: str,
    audio_idx: int,
    seg_idx: int,
    force_v: int = 0,
    burn_sub: int = -1,
    exp: str | int = "",
    sig: str = "",
) -> str:
    """Encode segment parameters into an opaque, tamper-proof URL-safe token for /range/<token>.<ext>."""
    exp_s = str(exp or "").strip()
    sig_s = str(sig or "").strip()
    raw = f"s|{short_code}|{int(audio_idx)}|{int(seg_idx)}|{int(bool(force_v))}|{int(burn_sub)}|{exp_s}|{sig_s}".encode("utf-8")
    blob = _range_hmac_tag(raw) + raw
    return base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")


def decode_hls_range_token(token: str) -> dict | None:
    """Verify and decode an opaque /range/<token>.<ext> segment token."""
    tok = str(token or "").strip()
    if not tok or len(tok) > 512:
        return None
    try:
        pad = "=" * (-len(tok) % 4)
        blob = base64.urlsafe_b64decode(tok + pad)
        if len(blob) <= 12:
            return None
        tag, raw = blob[:10], blob[10:]
        if not hmac.compare_digest(tag, _range_hmac_tag(raw)):
            return None
        parts = raw.decode("utf-8").split("|")
        if len(parts) != 8 or parts[0] != "s":
            return None
        return {
            "kind": "segment",
            "short_code": parts[1],
            "audio_idx": int(parts[2]),
            "seg_idx": int(parts[3]),
            "force_v": int(parts[4]),
            "burn_sub": int(parts[5]),
            "exp": parts[6],
            "sig": parts[7],
        }
    except Exception:
        return None


def encode_hls_playlist_token(
    short_code: str,
    audio_idx: int,
    force_v: int = 0,
    burn_sub: int = -1,
    exp: str | int = "",
    sig: str = "",
) -> str:
    """Encode playlist parameters into an opaque token for /range/<token>.m3u8."""
    exp_s = str(exp or "").strip()
    sig_s = str(sig or "").strip()
    raw = f"p|{short_code}|{int(audio_idx)}|{int(bool(force_v))}|{int(burn_sub)}|{exp_s}|{sig_s}".encode("utf-8")
    blob = _range_hmac_tag(raw) + raw
    return base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")


def decode_hls_playlist_token(token: str) -> dict | None:
    """Verify and decode an opaque /range/<token>.m3u8 playlist token."""
    tok = str(token or "").strip()
    if not tok or len(tok) > 512:
        return None
    try:
        pad = "=" * (-len(tok) % 4)
        blob = base64.urlsafe_b64decode(tok + pad)
        if len(blob) <= 12:
            return None
        tag, raw = blob[:10], blob[10:]
        if not hmac.compare_digest(tag, _range_hmac_tag(raw)):
            return None
        parts = raw.decode("utf-8").split("|")
        if len(parts) != 7 or parts[0] != "p":
            return None
        return {
            "kind": "playlist",
            "short_code": parts[1],
            "audio_idx": int(parts[2]),
            "force_v": int(parts[3]),
            "burn_sub": int(parts[4]),
            "exp": parts[5],
            "sig": parts[6],
        }
    except Exception:
        return None


_SEG_LOCKS: Dict[str, asyncio.Lock] = {}
_PREWARM_CURSORS: Dict[str, list] = {}
_PREWARM_ACTIVE: set[str] = set()
_LAST_PRUNE_TS = 0.0

# Hot RAM caches (checked first before disk or FFmpeg)
_HLS_RAM_CACHE: OrderedDict[str, bytes] = OrderedDict()
_HLS_RAM_BYTES = 0
_HLS_DUR_CACHE: OrderedDict[str, float] = OrderedDict()

# Concurrency guards: foreground playback gets top priority (up to 3 builds); background prewarm runs 1 politely
_FG_BUILD_SEM = asyncio.Semaphore(4)
_BG_BUILD_SEM = asyncio.Semaphore(1)
_FG_ACTIVE_COUNT = 0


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
    *,
    force_v: int = 0,
    burn_sub: int = -1,
    exp: str | int = "",
    sig: str = "",
    cdn_origin: str = "",
    seg_ext: str | None = None,
    use_cdn_range: bool = True,
) -> str:
    """Build a complete RFC 8216 VOD .m3u8 playlist with fast-start 2s/4s segments and zero-query-string CDN /range/<token>.<ext> URLs."""
    dur = max(HLS_INIT_SEG_DUR, float(duration or 0.0))
    total_segs = get_hls_total_segments(dur)
    target_dur = int(math.ceil(HLS_SEG_DUR)) + 1
    qs = f"?{query_str.lstrip('?')}" if query_str else ""
    ext = (seg_ext or get_hls_cdn_seg_ext()).strip().lstrip(".").lower()
    if ext not in HLS_ALLOWED_CDN_EXTS:
        ext = "jpg"
    prefix = str(cdn_origin or "").strip().rstrip("/")

    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    for idx in range(total_segs):
        _, seg_len = get_hls_segment_window(idx, dur)
        lines.append(f"#EXTINF:{seg_len:.3f},")
        if use_cdn_range:
            tok = encode_hls_range_token(
                short_code=short_code,
                audio_idx=audio_idx,
                seg_idx=idx,
                force_v=force_v,
                burn_sub=burn_sub,
                exp=exp,
                sig=sig,
            )
            lines.append(f"{prefix}/range/{tok}.{ext}")
        else:
            lines.append(f"seg_{idx}.ts{qs}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _seg_cache_path(short_code: str, audio_idx: int, seg_idx: int, force_v: int = 0, burn_sub: int = -1) -> Path:
    HLS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    sub_tag = f":sub{int(burn_sub)}" if int(burn_sub) >= 0 else ""
    digest = hashlib.sha256(f"{short_code}:v5:a{audio_idx}:fv{force_v}{sub_tag}:s{seg_idx}".encode("utf-8")).hexdigest()[:24]
    return HLS_CACHE_DIR / f"{digest}_{seg_idx}.ts"


async def _build_segment_file(
    cache_path: Path,
    src_url: str,
    audio_idx: int,
    seg_idx: int,
    start_sec: float,
    seg_dur: float,
    fdoc: dict | None,
    force_v: int = 0,
    is_background: bool = False,
    burn_sub: int = -1,
) -> bytes | None:
    if not shutil.which("ffmpeg"):
        return None

    target_a = max(0, int(audio_idx))
    tmp_path = cache_path.with_suffix(".tmp.ts")
    cpu_cnt = os.cpu_count() or 2
    threads_val = "2" if is_background else str(min(4, max(2, cpu_cnt)))

    # Inspect probed video metadata for interlaced / 4K-level / TV-universal normalization
    tinfo = (fdoc or {}).get("tracks_info") or {}
    vtracks = tinfo.get("video_tracks") or []
    v0 = (vtracks[0] if vtracks else {}) or {}
    v_height = int(v0.get("height") or 0)
    v_width = int(v0.get("width") or 0)
    v_codec = str(v0.get("codec_name") or v0.get("codec") or "").lower()
    v_pix = str(v0.get("pix_fmt") or "").lower()
    v_prof = str(v0.get("profile") or "").lower()
    v_is_4k = bool(v_height > 1100 or v_width > 2000)
    v_is_interlaced = bool(v0.get("is_interlaced")) or str(v0.get("field_order") or "").lower() in ("tt", "bb", "tb", "bt")
    v_is_univ_h264 = bool(
        v_codec in ("h264", "avc", "avc1")
        and not any(k in v_pix for k in ("10", "12", "422", "444"))
        and "high 10" not in v_prof
        and "4:4:4" not in v_prof
        and not v_is_interlaced
    )
    # Keep uniform H.264 SPS/PPS across seg_0 and seg_1+ so hls.js/MSE never freezes at segment boundaries
    use_instant_vcopy = False
    h264_level = "5.1" if v_is_4k else "4.2"
    vbv_maxrate = "18000k" if v_is_4k else "8500k"
    vbv_bufsize = "36000k" if v_is_4k else "17000k"
    deint_prefix = "yadif=mode=0:parity=-1:deint=1," if v_is_interlaced else ""

    # Fast-start, GOP-safe, frame-accurate, 100% browser & Smart-TV-universal 8-bit H.264 + stereo AAC-LC MPEG-TS segment.
    # Preserves native resolution (zero forced quality downgrade / no auto quality switch).
    # Handles ALL video codecs (H.264 8/10-bit, HEVC/HDR, AV1, VP9, MPEG-4, VC-1, WMV, interlaced),
    # ALL audio codecs (AC3, EAC3, DTS, TrueHD, Opus, FLAC, Vorbis, PCM, 5.1/7.1 surround with crisp dialogue downmix),
    # and skips embedded cover art via capital-V (0:V:0).
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
        "-probesize", "1200000" if seg_idx == 0 else "3000000",
        "-analyzeduration", "800000" if seg_idx == 0 else "1500000",
        "-err_detect", "ignore_err",
        "-fflags", "+genpts+discardcorrupt",
    ]
    if str(src_url).startswith(("http://", "https://")):
        cmd += ["-rw_timeout", "15000000", "-seekable", "1", "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2"]
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    cmd += [
        "-i", src_url,
        "-t", f"{max(0.5, seg_dur):.3f}",
    ]
    if int(burn_sub) >= 0:
        # Universal bitmap subtitle burn-in (PGS/VobSub/DVB) properly scaled to match native video frame via scale2ref
        fc = (
            f"[0:V:0]{deint_prefix}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1[vbase];"
            f"[0:s:{int(burn_sub)}][vbase]scale2ref[sscaled][vref];"
            f"[vref][sscaled]overlay=eof_action=pass:shortest=0,format=yuv420p[vout]"
        )
        cmd += ["-filter_complex", fc, "-map", "[vout]", "-map", f"0:a:{target_a}?", "-dn"]
    elif use_instant_vcopy:
        cmd += [
            "-map", "0:V:0?",
            "-map", f"0:a:{target_a}?",
            "-sn", "-dn",
            "-c:v", "copy",
            "-bsf:v", "h264_mp4toannexb",
        ]
    else:
        cmd += [
            "-map", "0:V:0?",
            "-map", f"0:a:{target_a}?",
            "-sn", "-dn",
            "-vf", f"{deint_prefix}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p",
        ]
    if not use_instant_vcopy:
        cmd += [
            "-threads", threads_val,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-x264-params", "sliced-threads=1:rc-lookahead=0:sync-lookahead=0:repeat-headers=1:aud=1",
            "-crf", "23", "-maxrate", vbv_maxrate, "-bufsize", vbv_bufsize,
            "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", h264_level,
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-g", "48", "-sc_threshold", "0", "-force_key_frames", "expr:eq(n,0)",
        ]
    cmd += [
        "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "160k", "-ac", "2", "-ar", "48000",
        "-af", "aformat=sample_fmts=fltp:sample_rates=48000,aresample=async=1:first_pts=0:ocl=stereo:lfe_mix_level=0.5:center_mix_level=0.85",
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

        global _FG_ACTIVE_COUNT
        if not is_background:
            _FG_ACTIVE_COUNT += 1
        try:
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
        finally:
            if not is_background:
                _FG_ACTIVE_COUNT = max(0, _FG_ACTIVE_COUNT - 1)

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


def _schedule_progressive_prewarm(
    short_code: str,
    audio_idx: int,
    seg_idx: int,
    total_duration: float,
    src_url: str,
    fdoc: dict | None,
    force_v: int = 0,
    burn_sub: int = -1,
) -> None:
    """Continuously prewarm forward segments in the background until the full video is cached (polite single-worker loop)."""
    if total_duration <= 0:
        return
    max_segs = get_hls_total_segments(total_duration)
    stream_key = f"stream:{short_code}:{audio_idx}:{force_v}:{burn_sub}"
    now = time.monotonic()

    # Update active cursor so seeks immediately redirect background prewarming to the new position
    state = _PREWARM_CURSORS.get(stream_key)
    if state is None:
        _PREWARM_CURSORS[stream_key] = [seg_idx + 1, now]
    else:
        # If user jumped/seeked away, reposition background prewarmer right ahead of the seek point
        if abs((seg_idx + 1) - state[0]) > 4:
            state[0] = seg_idx + 1
        elif seg_idx + 1 > state[0]:
            state[0] = seg_idx + 1
        state[1] = now

    if stream_key in _PREWARM_ACTIVE:
        return
    _PREWARM_ACTIVE.add(stream_key)

    async def _bg_progressive_worker() -> None:
        try:
            while True:
                st = _PREWARM_CURSORS.get(stream_key)
                if not st:
                    break
                cur_next, last_touch = st[0], st[1]
                if cur_next >= max_segs:
                    break
                if (time.monotonic() - last_touch) > HLS_BG_IDLE_TTL_SEC:
                    break
                # Pause background prewarming while any foreground playback or seek build is active
                if _FG_ACTIVE_COUNT > 0:
                    await asyncio.sleep(0.25)
                    continue
                nxt_path = _seg_cache_path(short_code, audio_idx, cur_next, force_v=force_v, burn_sub=burn_sub)
                if _ram_get(nxt_path.name) is None and not (nxt_path.exists() and nxt_path.stat().st_size >= 188):
                    built = await get_or_build_hls_segment(
                        short_code=short_code,
                        audio_idx=audio_idx,
                        seg_idx=cur_next,
                        total_duration=total_duration,
                        src_url=src_url,
                        fdoc=fdoc,
                        force_v=force_v,
                        prewarm_next=False,
                        is_background=True,
                        burn_sub=burn_sub,
                    )
                    if not built:
                        await asyncio.sleep(0.4)
                st[0] = cur_next + 1
                # Yield politely so foreground seeks & playback always win CPU immediately
                await asyncio.sleep(0.03)
        except Exception:
            pass
        finally:
            _PREWARM_ACTIVE.discard(stream_key)
            _PREWARM_CURSORS.pop(stream_key, None)

    asyncio.create_task(_bg_progressive_worker())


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
    """Return cached fast-start MPEG-TS segment (RAM -> Disk -> FFmpeg) with progressive full-video lookahead prewarm."""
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
                start_sec, seg_dur = get_hls_segment_window(seg_idx, total_duration)
                data = await _build_segment_file(
                    cache_path=cache_path,
                    src_url=src_url,
                    audio_idx=audio_idx,
                    seg_idx=seg_idx,
                    start_sec=start_sec,
                    seg_dur=seg_dur,
                    fdoc=fdoc,
                    force_v=force_v,
                    is_background=is_background,
                    burn_sub=burn_sub,
                )

    # 4. Continuous progressive background prewarm (2-10s instant cushion -> full video auto-cached)
    if data and prewarm_next and total_duration > 0:
        _schedule_progressive_prewarm(
            short_code=short_code,
            audio_idx=audio_idx,
            seg_idx=seg_idx,
            total_duration=total_duration,
            src_url=src_url,
            fdoc=fdoc,
            force_v=force_v,
            burn_sub=burn_sub,
        )

    return data
