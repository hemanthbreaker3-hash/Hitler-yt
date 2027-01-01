"""
Virtual-VOD HLS Streaming Engine (OTT-grade, zero pre-transcode, VPS-safe).

Works identically for Telegram watch links and external download links (ext_*):
  - Master playlist:   /api/hls/{short_code}/master.m3u8
  - Video playlist:    /api/hls/{short_code}/video.m3u8
  - Audio playlist:    /api/hls/{short_code}/audio/{a_idx}.m3u8
  - Subtitle playlist: /api/hls/{short_code}/sub/{s_idx}.m3u8
  - Video segment:     /api/hls/{short_code}/v/{seg_idx}.ts
  - Audio segment:     /api/hls/{short_code}/a/{a_idx}/{seg_idx}.ts
  - Subtitle VTT:      /api/hls/{short_code}/s/{s_idx}/sub.vtt

Features:
  - Instant VOD duration & scrub-anywhere seek via HTTP 206 Range seek (-ss before -i)
  - Separate video + audio MPEG-TS renditions with exact -output_ts_offset PTS alignment
    so switching audio tracks in hls.js is instantaneous & lip-synced on ALL browsers
  - Language-only track labels (no codec/bitrate/channel clutter)
  - Single-flight segment deduplication (asyncio.Event) + 1-segment lookahead prefetch
  - Bounded LRU disk cache (/tmp/hitler_hls_cache, max 150 MB / 20 min TTL)
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import shutil
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

HLS_SEG_DURATION = 6.0  # 6-second OTT standard VOD segments
HLS_CACHE_DIR = "/tmp/hitler_hls_cache"
HLS_CACHE_MAX_BYTES = 150 * 1024 * 1024  # 150 MB hard cap for VPS cleanliness
HLS_CACHE_TTL_SEC = 1200.0  # 20 minutes

_HLS_SEG_SEM = asyncio.Semaphore(4)
_INFLIGHT: dict[str, asyncio.Event] = {}

_ISO_LANG_MAP = {
    "tel": ("Telugu", "te"), "te": ("Telugu", "te"),
    "hin": ("Hindi", "hi"), "hi": ("Hindi", "hi"),
    "tam": ("Tamil", "ta"), "ta": ("Tamil", "ta"),
    "mal": ("Malayalam", "ml"), "ml": ("Malayalam", "ml"),
    "kan": ("Kannada", "kn"), "kn": ("Kannada", "kn"),
    "eng": ("English", "en"), "en": ("English", "en"),
    "jpn": ("Japanese", "ja"), "ja": ("Japanese", "ja"), "jap": ("Japanese", "ja"),
    "kor": ("Korean", "ko"), "ko": ("Korean", "ko"),
    "ben": ("Bengali", "bn"), "bn": ("Bengali", "bn"),
    "mar": ("Marathi", "mr"), "mr": ("Marathi", "mr"),
    "guj": ("Gujarati", "gu"), "gu": ("Gujarati", "gu"),
    "pan": ("Punjabi", "pa"), "pa": ("Punjabi", "pa"),
    "spa": ("Spanish", "es"), "es": ("Spanish", "es"),
    "fre": ("French", "fr"), "fra": ("French", "fr"), "fr": ("French", "fr"),
    "ger": ("German", "de"), "deu": ("German", "de"), "de": ("German", "de"),
    "ita": ("Italian", "it"), "it": ("Italian", "it"),
    "por": ("Portuguese", "pt"), "pt": ("Portuguese", "pt"),
    "rus": ("Russian", "ru"), "ru": ("Russian", "ru"),
    "ara": ("Arabic", "ar"), "ar": ("Arabic", "ar"),
    "chi": ("Chinese", "zh"), "zho": ("Chinese", "zh"), "zh": ("Chinese", "zh"),
    "tur": ("Turkish", "tr"), "tr": ("Turkish", "tr"),
    "tha": ("Thai", "th"), "th": ("Thai", "th"),
    "ind": ("Indonesian", "id"), "id": ("Indonesian", "id"),
    "vie": ("Vietnamese", "vi"), "vi": ("Vietnamese", "vi"),
    "urd": ("Urdu", "ur"), "ur": ("Urdu", "ur"),
    "und": ("Unknown", "und"),
}

_BITMAP_SUB_CODECS = frozenset({
    "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "vobsub", "dvb_subtitle", "xsub",
})


def format_lang_label(raw_lang: str, fallback: str) -> tuple[str, str]:
    """Return (Human Language Name, ISO code) with zero technical metadata."""
    s = str(raw_lang or "").strip()
    if not s:
        return fallback, "und"
    key = re.split(r"[-_\s]", s.lower())[0]
    if key in _ISO_LANG_MAP:
        return _ISO_LANG_MAP[key]
    clean = re.sub(r"[^A-Za-z ]+", "", s).strip()
    return (clean[:1].upper() + clean[1:]) if clean else fallback, key[:3] or "und"


def _esc_attr(val: str) -> str:
    return str(val or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def _needs_video_transcode(vtrack: dict[str, Any]) -> tuple[bool, bool]:
    """Return (needs_transcode, is_hevc) for browser-safe HLS MPEG-TS video."""
    vcodec = str(vtrack.get("codec_name") or vtrack.get("codec") or "").lower()
    vpix = str(vtrack.get("pix_fmt") or "").lower()
    vprof = str(vtrack.get("profile") or "").lower()
    is_hevc = bool(re.match(r"^(hevc|h265|hev1|hvc1)", vcodec))
    is_h264 = bool(re.match(r"^(h264|avc)", vcodec))
    is_10bit_or_444 = any(k in vpix for k in ("10le", "10be", "12le", "444", "422")) or "high 10" in vprof or "4:4:4" in vprof
    # In MPEG-TS HLS on Chrome/Firefox/Android MSE, H.264 8-bit copy is universally playable;
    # HEVC / 10-bit / VP9 / AV1 / legacy MPEG4 are transcoded cleanly to H.264 8-bit ultrafast.
    if is_h264 and not is_10bit_or_444:
        return False, False
    return True, is_hevc


def compute_segment_count(duration: float, seg_dur: float = HLS_SEG_DURATION) -> int:
    dur = max(float(duration or 0.0), seg_dur)
    return max(1, int(math.ceil(dur / seg_dur)))


def build_master_playlist(
    short_code: str,
    tracks_info: dict[str, Any],
    qs: str = "",
) -> str:
    """Build HLS master.m3u8 with language-only audio & subtitle renditions."""
    atracks = tracks_info.get("audio_tracks") or []
    stracks = tracks_info.get("subtitle_tracks") or []
    vtracks = tracks_info.get("video_tracks") or []
    v0 = (vtracks[0] if vtracks else {}) or {}

    lines = ["#EXTM3U", "#EXT-X-VERSION:4", "#EXT-X-INDEPENDENT-SEGMENTS"]

    # 1. Subtitles (text-based only, language-only labels)
    valid_subs: list[tuple[int, str, str]] = []
    sub_counts: dict[str, int] = {}
    for idx, tr in enumerate(stracks):
        codec = str((tr or {}).get("codec_name") or (tr or {}).get("codec") or "").lower()
        if codec in _BITMAP_SUB_CODECS:
            continue
        name, lang = format_lang_label((tr or {}).get("language") or (tr or {}).get("lang") or "", f"Subtitle {idx + 1}")
        sub_counts[name] = sub_counts.get(name, 0) + 1
        valid_subs.append((idx, name, lang))

    sub_seen: dict[str, int] = {}
    has_subs = len(valid_subs) > 0
    for idx, base_name, lang in valid_subs:
        sub_seen[base_name] = sub_seen.get(base_name, 0) + 1
        disp = f"{base_name} #{sub_seen[base_name]}" if sub_counts[base_name] > 1 else base_name
        uri = f"/api/hls/{short_code}/sub/{idx}.m3u8{qs}"
        lines.append(
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{_esc_attr(disp)}",'
            f'LANGUAGE="{_esc_attr(lang)}",DEFAULT=NO,AUTOSELECT=NO,URI="{uri}"'
        )

    # 2. Audio tracks (language-only labels, zero codec/channel clutter)
    has_audio = len(atracks) > 0
    aud_names: list[tuple[int, str, str]] = []
    aud_counts: dict[str, int] = {}
    for idx, tr in enumerate(atracks):
        name, lang = format_lang_label((tr or {}).get("language") or (tr or {}).get("lang") or "", f"Audio {idx + 1}")
        aud_counts[name] = aud_counts.get(name, 0) + 1
        aud_names.append((idx, name, lang))

    aud_seen: dict[str, int] = {}
    for pos, (idx, base_name, lang) in enumerate(aud_names):
        aud_seen[base_name] = aud_seen.get(base_name, 0) + 1
        disp = f"{base_name} #{aud_seen[base_name]}" if aud_counts[base_name] > 1 else base_name
        is_def = "YES" if pos == 0 else "NO"
        uri = f"/api/hls/{short_code}/audio/{idx}.m3u8{qs}"
        lines.append(
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{_esc_attr(disp)}",'
            f'LANGUAGE="{_esc_attr(lang)}",DEFAULT={is_def},AUTOSELECT={is_def},URI="{uri}"'
        )

    # 3. Video variant stream
    width = int(v0.get("width") or 1280)
    height = int(v0.get("height") or 720)
    bw = 3200000 if height >= 1080 else (1800000 if height >= 720 else 950000)
    attrs = [
        f"BANDWIDTH={bw}",
        f"RESOLUTION={max(320, width)}x{max(180, height)}",
        'CODECS="avc1.640028,mp4a.40.2"',
    ]
    if has_audio:
        attrs.append('AUDIO="audio"')
    if has_subs:
        attrs.append('SUBTITLES="subs"')
    lines.append(f"#EXT-X-STREAM-INF:{','.join(attrs)}")
    lines.append(f"/api/hls/{short_code}/video.m3u8{qs}")
    return "\n".join(lines) + "\n"


def build_media_playlist(
    short_code: str,
    duration: float,
    seg_url_template: str,
    seg_dur: float = HLS_SEG_DURATION,
) -> str:
    """Build Virtual-VOD media playlist (.m3u8) with exact segment durations."""
    dur = max(float(duration or 0.0), seg_dur)
    total = compute_segment_count(dur, seg_dur)
    target_dur = int(math.ceil(seg_dur))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:4",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
    ]
    for i in range(total):
        start = i * seg_dur
        rem = dur - start
        this_dur = min(seg_dur, max(0.2, rem))
        lines.append(f"#EXTINF:{this_dur:.3f},")
        lines.append(seg_url_template.format(short_code=short_code, seg_idx=i))
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def build_subtitle_playlist(
    short_code: str,
    sub_idx: int,
    duration: float,
    qs: str = "",
) -> str:
    """Build WebVTT subtitle HLS playlist referencing the single full/cached VTT endpoint."""
    dur = max(float(duration or 0.0), 60.0)
    target_dur = int(math.ceil(dur))
    return "\n".join([
        "#EXTM3U",
        "#EXT-X-VERSION:4",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXTINF:{dur:.3f},",
        f"/api/hls/{short_code}/s/{sub_idx}/sub.vtt{qs}",
        "#EXT-X-ENDLIST",
        "",
    ])


def _seg_cache_path(short_code: str, kind: str, track_idx: int, seg_idx: int) -> str:
    os.makedirs(HLS_CACHE_DIR, exist_ok=True)
    key = hashlib.sha256(f"{short_code}:{kind}:{track_idx}:{seg_idx}".encode("utf-8")).hexdigest()[:24]
    return os.path.join(HLS_CACHE_DIR, f"{key}.ts")


async def generate_ts_segment(
    short_code: str,
    kind: str,  # "v" or "a"
    track_idx: int,
    seg_idx: int,
    duration: float,
    src_urls: list[str],
    vtrack: Optional[dict[str, Any]] = None,
    seg_dur: float = HLS_SEG_DURATION,
) -> bytes:
    """Generate (or serve from LRU disk cache) a PTS-aligned MPEG-TS video or audio segment."""
    cache_path = _seg_cache_path(short_code, kind, track_idx, seg_idx)
    if os.path.exists(cache_path) and os.path.getsize(cache_path) > 188:
        try:
            os.utime(cache_path, None)
        except Exception:
            pass
        with open(cache_path, "rb") as f:
            return f.read()

    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not installed on server")

    # Single-flight deduplication so parallel requests for the same segment share one FFmpeg run
    inflight_key = cache_path
    existing_ev = _INFLIGHT.get(inflight_key)
    if existing_ev is not None:
        try:
            await asyncio.wait_for(existing_ev.wait(), timeout=45.0)
        except asyncio.TimeoutError:
            pass
        if os.path.exists(cache_path) and os.path.getsize(cache_path) > 188:
            with open(cache_path, "rb") as f:
                return f.read()

    ev = asyncio.Event()
    _INFLIGHT[inflight_key] = ev
    proc = None
    try:
        start_sec = max(0.0, seg_idx * seg_dur)
        rem = max(0.5, float(duration or (start_sec + seg_dur)) - start_sec)
        clip_dur = min(seg_dur, rem)

        async with _HLS_SEG_SEM:
            if os.path.exists(cache_path) and os.path.getsize(cache_path) > 188:
                with open(cache_path, "rb") as f:
                    return f.read()

            stdout = b""
            base_needs_tx = _needs_video_transcode(vtrack or {})[0] if kind == "v" else False
            video_modes = ([True] if base_needs_tx else [False, True]) if kind == "v" else [False]
            for cand_url in src_urls:
                for force_tx in video_modes:
                    cmd = [
                        "ffmpeg", "-nostdin", "-loglevel", "error",
                        "-threads", "1",
                        "-user_agent", "Mozilla/5.0",
                        "-probesize", "2000000", "-analyzeduration", "1500000", "-fflags", "+genpts+discardcorrupt",
                        "-seekable", "1",
                        "-reconnect", "1", "-reconnect_streamed", "1",
                        "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2",
                    ]
                    if start_sec > 0.05:
                        cmd += ["-ss", f"{start_sec:.3f}"]
                    cmd += ["-i", cand_url, "-t", f"{clip_dur:.3f}"]

                    if kind == "v":
                        cmd += ["-map", "0:v:0", "-an", "-sn", "-dn"]
                        if force_tx:
                            cmd += [
                                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                                "-crf", "23", "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.0",
                                "-g", "48", "-keyint_min", "48",
                                "-vf", "scale='min(1280,iw)':-2",
                            ]
                        else:
                            cmd += ["-c:v", "copy", "-bsf:v", "h264_mp4toannexb"]
                    else:
                        cmd += [
                            "-map", f"0:a:{track_idx}", "-vn", "-sn", "-dn",
                            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "160k", "-ac", "2", "-ar", "48000",
                        ]

                    cmd += [
                        "-output_ts_offset", f"{start_sec:.3f}",
                        "-muxdelay", "0", "-muxpreload", "0",
                        "-f", "mpegts",
                        "pipe:1",
                    ]

                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=45.0)
                    if proc.returncode == 0 and len(stdout) > 188:
                        break
                if proc is not None and proc.returncode == 0 and len(stdout) > 188:
                    break

            if not stdout or len(stdout) <= 188:
                raise RuntimeError(f"HLS segment generation failed ({kind}:{track_idx}:{seg_idx})")

            tmp_path = f"{cache_path}.tmp.{os.getpid()}.{id(ev)}"
            try:
                with open(tmp_path, "wb") as f:
                    f.write(stdout)
                os.replace(tmp_path, cache_path)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except Exception:
                    pass
            return stdout
    except BaseException:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        raise
    finally:
        ev.set()
        _INFLIGHT.pop(inflight_key, None)


def schedule_next_segment_prefetch(
    short_code: str,
    kind: str,
    track_idx: int,
    seg_idx: int,
    duration: float,
    src_urls: list[str],
    vtrack: Optional[dict[str, Any]] = None,
    lookahead: int = 2,
) -> None:
    """Quietly pre-generate segments n+1..n+2 in the background for zero-stall OTT playback."""
    total = compute_segment_count(duration)
    targets = []
    for step in range(1, max(1, lookahead) + 1):
        nxt = seg_idx + step
        if nxt >= total:
            break
        nxt_path = _seg_cache_path(short_code, kind, track_idx, nxt)
        if not (os.path.exists(nxt_path) or nxt_path in _INFLIGHT):
            targets.append(nxt)
    if not targets:
        return

    async def _run():
        for nxt in targets:
            try:
                await generate_ts_segment(short_code, kind, track_idx, nxt, duration, src_urls, vtrack)
            except Exception:
                break

    try:
        asyncio.create_task(_run())
    except Exception:
        pass


def schedule_hls_startup_prewarm(
    short_code: str,
    duration: float,
    src_urls: list[str],
    vtrack: Optional[dict[str, Any]] = None,
    has_audio: bool = True,
) -> None:
    """Pre-generate video seg 0 + audio 0 seg 0 immediately when master.m3u8 is fetched."""
    async def _warm(kind: str, tidx: int):
        p0 = _seg_cache_path(short_code, kind, tidx, 0)
        if os.path.exists(p0) or p0 in _INFLIGHT:
            return
        try:
            await generate_ts_segment(short_code, kind, tidx, 0, duration, src_urls, vtrack if kind == "v" else None)
        except Exception:
            pass

    try:
        asyncio.create_task(_warm("v", 0))
        if has_audio:
            asyncio.create_task(_warm("a", 0))
    except Exception:
        pass


def cleanup_hls_cache(max_bytes: int = HLS_CACHE_MAX_BYTES, ttl_sec: float = HLS_CACHE_TTL_SEC) -> int:
    """Evict expired or LRU HLS segments so /tmp/hitler_hls_cache never bloats the VPS."""
    if not os.path.isdir(HLS_CACHE_DIR):
        return 0
    now = time.time()
    entries: list[tuple[float, int, str]] = []
    removed = 0
    total_sz = 0
    try:
        for fn in os.listdir(HLS_CACHE_DIR):
            p = os.path.join(HLS_CACHE_DIR, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if (now - st.st_mtime) > ttl_sec or fn.endswith(".tmp"):
                try:
                    os.unlink(p)
                    removed += 1
                except OSError:
                    pass
            else:
                entries.append((st.st_mtime, st.st_size, p))
                total_sz += st.st_size
        if total_sz > max_bytes:
            entries.sort(key=lambda x: x[0])  # oldest first
            for _, sz, p in entries:
                if total_sz <= max_bytes:
                    break
                try:
                    os.unlink(p)
                    total_sz -= sz
                    removed += 1
                except OSError:
                    pass
    except Exception:
        pass
    return removed
