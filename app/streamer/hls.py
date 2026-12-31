"""Continuous-Pipeline Multivariant Virtual-VOD OTT HLS Engine
(Eyevinn/hls-m3u8 RFC 8216bis-22 compliant + video-dev/hls.js v1.7.5 native Multi-Audio & Multi-Subtitle).

Key architecture:
  - True RFC 8216bis-22 Multivariant Master Playlist (/api/hls/<sc>/master.m3u8):
      * #EXT-X-MEDIA:TYPE=AUDIO for every audio track (instant hls.audioTrack switching with ZERO video reload!)
      * #EXT-X-MEDIA:TYPE=SUBTITLES for every text subtitle track (WebVTT with X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0)
      * Single native-resolution #EXT-X-STREAM-INF (strictly NO auto quality downgrade / switching)
  - Continuous sliding-window FFmpeg `-f hls` producer for both demuxed video (`-an`) and ultra-fast audio (`-vn`):
      * Zero per-segment re-probing/re-seeking, zero AAC boundary gaps, async stderr draining (zero pipe deadlock).
      * Atomic `+temp_file` writes so every segment is guaranteed complete (`0x47` sync byte) before serving.
      * Instant seek repositioning & single-segment fallback if needed.
  - Universal codec & Smart TV support:
      * Skips embedded cover art (`0:V:0`).
      * Normalizes H.264 8/10-bit, HEVC/x265 HDR, AV1, VP9, interlaced, and legacy codecs at native resolution
        to TV-safe 8-bit H.264 High@4.2/5.1 yuv420p (`repeat-headers=1:aud=1`, VBV caps, closed 4s GOPs).
      * Downmixes 5.1/7.1 EAC3/Atmos/AC3/DTS/TrueHD/Opus/FLAC to crisp dialogue-balanced stereo AAC-LC (48kHz).
      * Scales bitmap subtitles (PGS/VobSub/DVB) to native video resolution via `scale2ref` burn-in.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import math
import os
import re
import shutil
import time
from collections import OrderedDict
from pathlib import Path
from typing import Dict

from app.security import get_signing_secret

logger = logging.getLogger(__name__)

# Uniform 4.0s GOP-exact HLS segments for continuous FFmpeg `-f hls` zero-gap streaming & fast <2s startup
HLS_INIT_SEG_DUR = 4.0
HLS_INIT_SEG_COUNT = 0
HLS_SEG_DUR = 4.0

HLS_CACHE_DIR = Path("/tmp/hitler_hls_cache")
HLS_CACHE_MAX_BYTES = 1536 * 1024 * 1024  # 1.5 GiB disk LRU cap
HLS_RAM_MAX_BYTES = 256 * 1024 * 1024     # 256 MiB hot RAM LRU cache
HLS_BG_IDLE_TTL_SEC = 90.0                # Auto-stop idle continuous FFmpeg runner after 90s untouched

# Cloudflare caches strictly by URL file extension on all plans including Free.
HLS_ALLOWED_CDN_EXTS = frozenset({"jpg", "jpeg", "png", "webp", "js", "css", "html", "ts"})
HLS_VALID_MEDIA_KINDS = frozenset({"av", "v", "a"})

_BITMAP_SUB_CODECS = frozenset({
    "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "vobsub",
    "dvb_subtitle", "dvbsub", "xsub", "hdmv_text_subtitle",
})

_LANG_MAP = {
    "eng": ("English", "en"), "en": ("English", "en"),
    "tel": ("Telugu", "te"), "te": ("Telugu", "te"),
    "hin": ("Hindi", "hi"), "hi": ("Hindi", "hi"),
    "tam": ("Tamil", "ta"), "ta": ("Tamil", "ta"),
    "mal": ("Malayalam", "ml"), "ml": ("Malayalam", "ml"),
    "kan": ("Kannada", "kn"), "kn": ("Kannada", "kn"),
    "jpn": ("Japanese", "ja"), "ja": ("Japanese", "ja"), "jap": ("Japanese", "ja"),
    "kor": ("Korean", "ko"), "ko": ("Korean", "ko"),
    "chi": ("Chinese", "zh"), "zho": ("Chinese", "zh"), "zh": ("Chinese", "zh"),
    "spa": ("Spanish", "es"), "es": ("Spanish", "es"),
    "fre": ("French", "fr"), "fra": ("French", "fr"), "fr": ("French", "fr"),
    "ger": ("German", "de"), "deu": ("German", "de"), "de": ("German", "de"),
    "ita": ("Italian", "it"), "it": ("Italian", "it"),
    "por": ("Portuguese", "pt"), "pt": ("Portuguese", "pt"),
    "rus": ("Russian", "ru"), "ru": ("Russian", "ru"),
    "ara": ("Arabic", "ar"), "ar": ("Arabic", "ar"),
    "ben": ("Bengali", "bn"), "bn": ("Bengali", "bn"),
    "mar": ("Marathi", "mr"), "mr": ("Marathi", "mr"),
    "guj": ("Gujarati", "gu"), "gu": ("Gujarati", "gu"),
    "pan": ("Punjabi", "pa"), "pa": ("Punjabi", "pa"),
    "urd": ("Urdu", "ur"), "ur": ("Urdu", "ur"),
    "ind": ("Indonesian", "id"), "id": ("Indonesian", "id"),
    "tha": ("Thai", "th"), "th": ("Thai", "th"),
    "vie": ("Vietnamese", "vi"), "vi": ("Vietnamese", "vi"),
    "tur": ("Turkish", "tr"), "tr": ("Turkish", "tr"),
}


def _esc_m3u8_attr(val: str) -> str:
    return str(val or "").replace('"', "'").replace("\r", " ").replace("\n", " ").strip()


def _friendly_track_lang(tr: dict, fallback_name: str) -> tuple[str, str]:
    raw_lang = str((tr or {}).get("language") or (tr or {}).get("lang") or "").strip().lower()
    raw_title = str((tr or {}).get("title") or "").strip()
    if raw_lang in _LANG_MAP:
        return _LANG_MAP[raw_lang]
    # Try matching language name inside title
    low_t = raw_title.lower()
    for code, (name, iso2) in _LANG_MAP.items():
        if name.lower() in low_t:
            return name, iso2
    if raw_title and not re.search(r"https?://|t\.me/|@[a-z0-9_]+", low_t) and len(raw_title) <= 28:
        iso = raw_lang[:3] if raw_lang and raw_lang != "und" else "und"
        return raw_title, iso
    return fallback_name, (raw_lang[:3] if raw_lang else "und")


def get_hls_cdn_seg_ext() -> str:
    ext = (os.environ.get("HLS_CDN_SEG_EXT") or "jpg").strip().lstrip(".").lower()
    return ext if ext in HLS_ALLOWED_CDN_EXTS else "jpg"


def calc_min_hls_version(*, independent_segments: bool = True, float_extinf: bool = True) -> int:
    """Mirror Eyevinn/hls-m3u8 CalcMinVersion() rules (RFC 8216 / rfc8216bis-22)."""
    ver = 3 if float_extinf else 1
    if independent_segments:
        ver = max(ver, 6)
    return ver


def get_hls_total_segments(duration: float) -> int:
    """Return total segment count for uniform 4.0s VOD HLS layout."""
    dur = max(HLS_SEG_DUR, float(duration or 0.0))
    return max(1, int(math.ceil(dur / HLS_SEG_DUR)))


def get_hls_segment_window(seg_idx: int, total_duration: float) -> tuple[float, float]:
    """Return deterministic (start_sec, seg_dur) for any segment index."""
    idx = max(0, int(seg_idx))
    dur = max(HLS_SEG_DUR, float(total_duration or HLS_SEG_DUR))
    start = idx * HLS_SEG_DUR
    seg_len = min(HLS_SEG_DUR, max(0.5, dur - start))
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
    media_kind: str = "av",
) -> str:
    """Encode segment parameters into an opaque, tamper-proof URL-safe token for /range/<token>.<ext>."""
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    exp_s = str(exp or "").strip()
    sig_s = str(sig or "").strip()
    if mk == "av":
        raw = f"s|{short_code}|{int(audio_idx)}|{int(seg_idx)}|{int(bool(force_v))}|{int(burn_sub)}|{exp_s}|{sig_s}".encode("utf-8")
    else:
        raw = f"s|{short_code}|{int(audio_idx)}|{int(seg_idx)}|{int(bool(force_v))}|{int(burn_sub)}|{exp_s}|{sig_s}|{mk}".encode("utf-8")
    blob = _range_hmac_tag(raw) + raw
    return base64.urlsafe_b64encode(blob).decode("ascii").rstrip("=")


def decode_hls_range_token(token: str) -> dict | None:
    """Verify and decode an opaque /range/<token>.<ext> segment token (supports av, v, a)."""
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
        if len(parts) not in (8, 9) or parts[0] != "s":
            return None
        mk = parts[8] if len(parts) == 9 and parts[8] in HLS_VALID_MEDIA_KINDS else "av"
        return {
            "kind": "segment",
            "short_code": parts[1],
            "audio_idx": int(parts[2]),
            "seg_idx": int(parts[3]),
            "force_v": int(parts[4]),
            "burn_sub": int(parts[5]),
            "exp": parts[6],
            "sig": parts[7],
            "media_kind": mk,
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
_LAST_PRUNE_TS = 0.0

# Hot RAM caches (checked first before disk or FFmpeg)
_HLS_RAM_CACHE: OrderedDict[str, bytes] = OrderedDict()
_HLS_RAM_BYTES = 0
_HLS_DUR_CACHE: OrderedDict[str, float] = OrderedDict()

# Continuous FFmpeg HLS runners keyed by stream_key -> runner dict
_CONTINUOUS_RUNNERS: Dict[str, dict] = {}
_RUNNER_LOCK = asyncio.Lock()
_MAX_CONCURRENT_RUNNERS = 6
_FG_BUILD_SEM = asyncio.Semaphore(6)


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
    """Keep /tmp/hitler_hls_cache under HLS_CACHE_MAX_BYTES by evicting oldest segment files."""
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
        for p in HLS_CACHE_DIR.rglob("*.ts"):
            if not p.is_file() or p.name.endswith(".tmp.ts"):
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


def build_hls_master_playlist(
    short_code: str,
    tracks_info: dict | None,
    *,
    default_audio_idx: int = 0,
    force_v: int = 0,
    burn_sub: int = -1,
    exp: str | int = "",
    sig: str = "",
    cdn_origin: str = "",
) -> str:
    """Build an RFC 8216bis-22 / Eyevinn/hls-m3u8 Multivariant Master Playlist with Multi-Audio & Multi-Subtitle."""
    tinfo = tracks_info if isinstance(tracks_info, dict) else {}
    vtracks = tinfo.get("video_tracks") or []
    atracks = tinfo.get("audio_tracks") or []
    stracks = tinfo.get("subtitle_tracks") or []
    v0 = (vtracks[0] if vtracks else {}) or {}

    v_w = int(v0.get("width") or 1920)
    v_h = int(v0.get("height") or 1080)
    is_4k = bool(v_h > 1100 or v_w > 2000)
    bandwidth = 14000000 if is_4k else 6500000
    codec_v = "avc1.640033" if is_4k else "avc1.64002a"

    prefix = str(cdn_origin or "").strip().rstrip("/")
    qs_common = []
    if exp:
        qs_common.append(f"exp={exp}")
    if sig:
        qs_common.append(f"sig={sig}")

    def _with_qs(path: str, extra: list[str] | None = None) -> str:
        parts = list(extra or []) + qs_common
        return f"{prefix}{path}" + (f"?{'&'.join(parts)}" if parts else "")

    hls_ver = calc_min_hls_version(independent_segments=True, float_extinf=True)
    lines = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{hls_ver}",
        "#EXT-X-INDEPENDENT-SEGMENTS",
    ]

    # 1. Audio renditions (#EXT-X-MEDIA:TYPE=AUDIO)
    if not atracks:
        atracks = [{"language": "und", "title": "Default", "channels": 2}]
    safe_def_a = max(0, min(len(atracks) - 1, int(default_audio_idx)))

    a_name_counts: Dict[str, int] = {}
    parsed_audio = []
    for idx, tr in enumerate(atracks):
        name, iso = _friendly_track_lang(tr, f"Audio {idx + 1}")
        a_name_counts[name] = a_name_counts.get(name, 0) + 1
        parsed_audio.append((idx, name, iso))

    a_seen: Dict[str, int] = {}
    for idx, name, iso in parsed_audio:
        disp = name
        if a_name_counts.get(name, 0) > 1:
            a_seen[name] = a_seen.get(name, 0) + 1
            disp = f"{name} #{a_seen[name]}"
        is_def = "YES" if idx == safe_def_a else "NO"
        uri = _with_qs(f"/api/hls/{short_code}/audio/a{idx}/index.m3u8")
        lines.append(
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{_esc_m3u8_attr(disp)}",'
            f'LANGUAGE="{_esc_m3u8_attr(iso)}",CHANNELS="2",AUTOSELECT=YES,DEFAULT={is_def},URI="{uri}"'
        )

    # 2. Text subtitle renditions (#EXT-X-MEDIA:TYPE=SUBTITLES) — bitmap subs handled via burn-in sub=<idx>
    text_subs = []
    s_name_counts: Dict[str, int] = {}
    for idx, tr in enumerate(stracks):
        scodec = str((tr or {}).get("codec_name") or (tr or {}).get("codec") or "").strip().lower()
        is_bmp = bool((tr or {}).get("is_bitmap")) or (scodec in _BITMAP_SUB_CODECS)
        if is_bmp:
            continue
        name, iso = _friendly_track_lang(tr, f"Subtitle {idx + 1}")
        title = str((tr or {}).get("title") or "").strip()
        is_forced = bool((tr or {}).get("is_forced")) or bool(re.search(r"forced|sign|song", title, re.I))
        s_name_counts[name] = s_name_counts.get(name, 0) + 1
        text_subs.append((idx, name, iso, title, is_forced))

    has_subs = len(text_subs) > 0
    s_seen: Dict[str, int] = {}
    for idx, name, iso, title, is_forced in text_subs:
        disp = name
        if s_name_counts.get(name, 0) > 1:
            s_seen[name] = s_seen.get(name, 0) + 1
            if is_forced:
                hint = "Forced"
            elif re.search(r"sdh|cc|hearing", title, re.I):
                hint = "SDH"
            elif re.search(r"full|dialogue|dialog|complete", title, re.I):
                hint = "Full"
            elif title and title.lower() != name.lower() and len(title) <= 20:
                hint = title
            else:
                hint = f"#{s_seen[name]}"
            disp = f"{name} ({hint})"
        forced_val = "YES" if is_forced else "NO"
        uri = _with_qs(f"/api/hls/{short_code}/sub/s{idx}/index.m3u8")
        lines.append(
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{_esc_m3u8_attr(disp)}",'
            f'LANGUAGE="{_esc_m3u8_attr(iso)}",AUTOSELECT=YES,DEFAULT=NO,FORCED={forced_val},URI="{uri}"'
        )

    # 3. Single native-resolution video rendition (strictly NO auto quality switching!)
    v_extra = []
    if force_v:
        v_extra.append("fv=1")
    if int(burn_sub) >= 0:
        v_extra.append(f"sub={int(burn_sub)}")
    video_uri = _with_qs(f"/api/hls/{short_code}/video/index.m3u8", v_extra)
    sub_attr = ',SUBTITLES="subs"' if has_subs else ""
    lines.append(
        f'#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={v_w}x{v_h},'
        f'CODECS="{codec_v},mp4a.40.2",AUDIO="audio"{sub_attr}'
    )
    lines.append(video_uri)
    return "\n".join(lines) + "\n"


def build_hls_subtitle_playlist(
    short_code: str,
    sub_idx: int,
    duration: float,
    *,
    exp: str | int = "",
    sig: str = "",
    cdn_origin: str = "",
) -> str:
    """Build an RFC 8216bis-22 VOD WebVTT subtitle media playlist pointing to full.vtt with X-TIMESTAMP-MAP."""
    dur = max(HLS_SEG_DUR, float(duration or 0.0))
    target_dur = int(math.ceil(dur)) + 1
    hls_ver = calc_min_hls_version(independent_segments=True, float_extinf=True)
    prefix = str(cdn_origin or "").strip().rstrip("/")
    qs = []
    if exp:
        qs.append(f"exp={exp}")
    if sig:
        qs.append(f"sig={sig}")
    vtt_uri = f"{prefix}/api/hls/{short_code}/sub/s{int(sub_idx)}/full.vtt" + (f"?{'&'.join(qs)}" if qs else "")
    lines = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{hls_ver}",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXTINF:{dur:.3f},",
        vtt_uri,
        "#EXT-X-ENDLIST",
    ]
    return "\n".join(lines) + "\n"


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
    media_kind: str = "av",
) -> str:
    """Build an Eyevinn/hls-m3u8 RFC 8216bis-22 compliant VOD .m3u8 playlist with CDN /range/<token>.<ext> URLs."""
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    dur = max(HLS_SEG_DUR, float(duration or 0.0))
    total_segs = get_hls_total_segments(dur)
    target_dur = int(math.ceil(HLS_SEG_DUR)) + 1
    hls_ver = calc_min_hls_version(independent_segments=True, float_extinf=True)
    qs = f"?{query_str.lstrip('?')}" if query_str else ""
    ext = (seg_ext or get_hls_cdn_seg_ext()).strip().lstrip(".").lower()
    if ext not in HLS_ALLOWED_CDN_EXTS:
        ext = "jpg"
    prefix = str(cdn_origin or "").strip().rstrip("/")

    lines = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{hls_ver}",
        f"#EXT-X-TARGETDURATION:{target_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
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
                media_kind=mk,
            )
            lines.append(f"{prefix}/range/{tok}.{ext}")
        else:
            lines.append(f"seg_{idx}.ts{qs}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _stream_dir(short_code: str, audio_idx: int, force_v: int = 0, burn_sub: int = -1, media_kind: str = "av") -> Path:
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    sub_tag = f":sub{int(burn_sub)}" if (int(burn_sub) >= 0 and mk != "a") else ""
    a_tag = f"a{int(audio_idx)}" if mk != "v" else "vonly"
    digest = hashlib.sha256(f"{short_code}:v7:{mk}:{a_tag}:fv{int(bool(force_v))}{sub_tag}".encode("utf-8")).hexdigest()[:20]
    d = HLS_CACHE_DIR / digest
    d.mkdir(parents=True, exist_ok=True)
    return d


def _seg_cache_path(short_code: str, audio_idx: int, seg_idx: int, force_v: int = 0, burn_sub: int = -1, media_kind: str = "av") -> Path:
    return _stream_dir(short_code, audio_idx, force_v=force_v, burn_sub=burn_sub, media_kind=media_kind) / f"seg_{int(seg_idx):05d}.ts"


def _build_common_codec_args(
    src_url: str,
    audio_idx: int,
    start_sec: float,
    fdoc: dict | None,
    burn_sub: int = -1,
    threads_val: str = "4",
    is_fast_start: bool = False,
    media_kind: str = "av",
) -> list[str]:
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    target_a = max(0, int(audio_idx))

    cmd = [
        "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
        "-probesize", "2000000" if is_fast_start else "3000000",
        "-analyzeduration", "1500000" if is_fast_start else "2000000",
        "-err_detect", "ignore_err",
        "-fflags", "+genpts+discardcorrupt",
    ]
    if str(src_url).startswith(("http://", "https://")):
        cmd += ["-rw_timeout", "20000000", "-seekable", "1", "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2"]
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    cmd += ["-i", src_url]

    # Ultra-fast audio-only demuxed stream (50x-100x real-time, near-zero CPU!)
    if mk == "a":
        cmd += [
            "-vn", "-sn", "-dn",
            "-map", f"0:a:{target_a}?",
            "-threads", "2",
            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "160k", "-ac", "2", "-ar", "48000",
            "-af", "aformat=sample_fmts=fltp:sample_rates=48000,aresample=async=1:first_pts=0:ocl=stereo:lfe_mix_level=0.5:center_mix_level=0.85",
            "-max_muxing_queue_size", "1024",
        ]
        return cmd

    tinfo = (fdoc or {}).get("tracks_info") or {}
    vtracks = tinfo.get("video_tracks") or []
    v0 = (vtracks[0] if vtracks else {}) or {}
    v_height = int(v0.get("height") or 0)
    v_width = int(v0.get("width") or 0)
    v_is_4k = bool(v_height > 1100 or v_width > 2000)
    v_is_interlaced = bool(v0.get("is_interlaced")) or str(v0.get("field_order") or "").lower() in ("tt", "bb", "tb", "bt")
    h264_level = "5.1" if v_is_4k else "4.2"
    vbv_maxrate = "16000k" if v_is_4k else "7500k"
    vbv_bufsize = "32000k" if v_is_4k else "15000k"
    deint_prefix = "yadif=mode=0:parity=-1:deint=1," if v_is_interlaced else ""

    if int(burn_sub) >= 0:
        fc = (
            f"[0:V:0]{deint_prefix}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1[vbase];"
            f"[0:s:{int(burn_sub)}][vbase]scale2ref[sscaled][vref];"
            f"[vref][sscaled]overlay=eof_action=pass:shortest=0,format=yuv420p[vout]"
        )
        cmd += ["-filter_complex", fc, "-map", "[vout]", "-dn"]
        if mk == "av":
            cmd += ["-map", f"0:a:{target_a}?"]
        else:
            cmd += ["-an"]
    else:
        cmd += ["-map", "0:V:0?", "-sn", "-dn"]
        if mk == "av":
            cmd += ["-map", f"0:a:{target_a}?"]
        else:
            cmd += ["-an"]
        cmd += ["-vf", f"{deint_prefix}scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,format=yuv420p"]

    cmd += [
        "-threads", threads_val,
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-x264-params", "sliced-threads=1:rc-lookahead=0:sync-lookahead=0:repeat-headers=1:aud=1",
        "-crf", "23", "-maxrate", vbv_maxrate, "-bufsize", vbv_bufsize,
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", h264_level,
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
        "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
        "-force_key_frames", f"expr:gte(t,n_forced*{int(HLS_SEG_DUR)})",
        "-max_muxing_queue_size", "2048",
    ]
    if mk == "av":
        cmd += [
            "-c:a", "aac", "-profile:a", "aac_low", "-b:a", "160k", "-ac", "2", "-ar", "48000",
            "-af", "aformat=sample_fmts=fltp:sample_rates=48000,aresample=async=1:first_pts=0:ocl=stereo:lfe_mix_level=0.5:center_mix_level=0.85",
        ]
    return cmd


async def _kill_runner(runner: dict | None) -> None:
    if not runner:
        return
    proc = runner.get("proc")
    if proc and proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except Exception:
            pass


async def _ensure_continuous_runner(
    stream_key: str,
    short_code: str,
    audio_idx: int,
    start_seg: int,
    total_duration: float,
    src_url: str,
    fdoc: dict | None,
    force_v: int = 0,
    burn_sub: int = -1,
    media_kind: str = "av",
) -> dict | None:
    """Start or reuse a continuous FFmpeg `-f hls` producer covering `start_seg` forward with zero per-segment overhead."""
    if not shutil.which("ffmpeg"):
        return None
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    now = time.monotonic()

    async with _RUNNER_LOCK:
        for k in list(_CONTINUOUS_RUNNERS.keys()):
            r = _CONTINUOUS_RUNNERS.get(k)
            if not r:
                continue
            proc = r.get("proc")
            dead = (proc is None) or (proc.returncode is not None)
            idle = (now - float(r.get("last_touch") or 0.0)) > HLS_BG_IDLE_TTL_SEC
            if dead or idle:
                _CONTINUOUS_RUNNERS.pop(k, None)
                if not dead:
                    asyncio.create_task(_kill_runner(r))

        existing = _CONTINUOUS_RUNNERS.get(stream_key)
        if existing and existing.get("proc") and existing["proc"].returncode is None:
            r_start = int(existing.get("start_seg") or 0)
            sdir: Path = existing["dir"]
            latest = int(existing.get("latest_seg") or r_start)
            try:
                for seg_f in sdir.glob("seg_*.ts"):
                    name = seg_f.name
                    if name.endswith(".tmp.ts") or len(name) < 12:
                        continue
                    try:
                        idx_num = int(name[4:-3])
                        if idx_num > latest and seg_f.stat().st_size >= 188:
                            latest = idx_num
                    except (ValueError, OSError):
                        continue
            except OSError:
                pass
            existing["latest_seg"] = latest
            if start_seg >= r_start and start_seg <= max(r_start, latest) + 12:
                existing["last_touch"] = now
                return existing
            _CONTINUOUS_RUNNERS.pop(stream_key, None)
            asyncio.create_task(_kill_runner(existing))

        while len(_CONTINUOUS_RUNNERS) >= _MAX_CONCURRENT_RUNNERS:
            oldest_k = min(_CONTINUOUS_RUNNERS.keys(), key=lambda k: float(_CONTINUOUS_RUNNERS[k].get("last_touch") or 0.0))
            old_r = _CONTINUOUS_RUNNERS.pop(oldest_k, None)
            asyncio.create_task(_kill_runner(old_r))

        sdir = _stream_dir(short_code, audio_idx, force_v=force_v, burn_sub=burn_sub, media_kind=mk)
        start_sec, _ = get_hls_segment_window(start_seg, total_duration)
        cpu_cnt = os.cpu_count() or 2
        threads_val = "2" if mk == "a" else str(min(4, max(2, cpu_cnt)))

        cmd = _build_common_codec_args(
            src_url=src_url,
            audio_idx=audio_idx,
            start_sec=start_sec,
            fdoc=fdoc,
            burn_sub=burn_sub,
            threads_val=threads_val,
            is_fast_start=(start_seg == 0),
            media_kind=mk,
        )
        seg_pattern = str(sdir / "seg_%05d.ts")
        live_m3u8 = str(sdir / f"runner_{start_seg}.m3u8")
        cmd += [
            "-output_ts_offset", f"{start_sec:.3f}",
            "-muxdelay", "0", "-muxpreload", "0",
            "-f", "hls",
            "-hls_time", f"{HLS_SEG_DUR:.3f}",
            "-hls_list_size", "0",
            "-hls_playlist_type", "event",
            "-hls_flags", "independent_segments+temp_file",
            "-start_number", str(int(start_seg)),
            "-hls_segment_filename", seg_pattern,
            live_m3u8,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as e:
            logger.warning("Failed to start continuous HLS runner (%s): %s", mk, e)
            return None

        runner = {
            "proc": proc,
            "start_seg": int(start_seg),
            "latest_seg": int(start_seg),
            "last_touch": now,
            "dir": sdir,
            "stream_key": stream_key,
        }
        _CONTINUOUS_RUNNERS[stream_key] = runner

        async def _drain_stderr(p_ref, skey: str) -> None:
            tail = bytearray()
            try:
                if p_ref and p_ref.stderr:
                    while True:
                        chunk = await p_ref.stderr.read(4096)
                        if not chunk:
                            break
                        tail.extend(chunk)
                        if len(tail) > 2048:
                            del tail[:-2048]
            except Exception:
                pass
            try:
                if p_ref and p_ref.returncode not in (None, 0, -9, -15) and tail:
                    logger.warning("Continuous HLS runner (%s) stderr: %s", skey, tail.decode("utf-8", errors="replace").strip()[:300])
            except Exception:
                pass

        asyncio.create_task(_drain_stderr(proc, stream_key))

        async def _watch_runner_cleanup(r: dict) -> None:
            try:
                while True:
                    await asyncio.sleep(10.0)
                    p = r.get("proc")
                    if not p or p.returncode is not None:
                        break
                    if (time.monotonic() - float(r.get("last_touch") or 0.0)) > HLS_BG_IDLE_TTL_SEC:
                        await _kill_runner(r)
                        break
                _prune_hls_cache()
            except Exception:
                pass
            finally:
                if _CONTINUOUS_RUNNERS.get(stream_key) is r:
                    _CONTINUOUS_RUNNERS.pop(stream_key, None)

        asyncio.create_task(_watch_runner_cleanup(runner))
        return runner


async def _build_single_segment_fallback(
    cache_path: Path,
    src_url: str,
    audio_idx: int,
    seg_idx: int,
    start_sec: float,
    seg_dur: float,
    fdoc: dict | None,
    burn_sub: int = -1,
    media_kind: str = "av",
) -> bytes | None:
    """Single-segment FFmpeg fallback if continuous runner exits early or fails."""
    if not shutil.which("ffmpeg"):
        return None
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    tmp_path = cache_path.with_suffix(".tmp.ts")
    cpu_cnt = os.cpu_count() or 2
    threads_val = "2" if mk == "a" else str(min(4, max(2, cpu_cnt)))

    cmd = _build_common_codec_args(
        src_url=src_url,
        audio_idx=audio_idx,
        start_sec=start_sec,
        fdoc=fdoc,
        burn_sub=burn_sub,
        threads_val=threads_val,
        is_fast_start=(seg_idx == 0),
        media_kind=mk,
    )
    cmd += [
        "-t", f"{max(0.5, seg_dur):.3f}",
        "-output_ts_offset", f"{start_sec:.3f}",
        "-muxdelay", "0", "-muxpreload", "0",
        "-f", "mpegts",
        str(tmp_path),
    ]
    async with _FG_BUILD_SEM:
        if cache_path.exists() and cache_path.stat().st_size >= 188:
            data = cache_path.read_bytes()
            if data and data[0] == 0x47:
                _ram_put(str(cache_path), data)
                return data
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=50.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            tmp_path.unlink(missing_ok=True)
            return None
        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size < 188:
            err_msg = (stderr or b"").decode("utf-8", errors="replace").strip()
            if err_msg:
                logger.warning("HLS single-seg fallback failed (%s/%s): %s", mk, cache_path.name, err_msg[:260])
            tmp_path.unlink(missing_ok=True)
            return None
        data = tmp_path.read_bytes()
        if not data or data[0] != 0x47:
            tmp_path.unlink(missing_ok=True)
            return None
        os.replace(tmp_path, cache_path)
        _ram_put(str(cache_path), data)
        _prune_hls_cache()
        return data


def _read_ready_segment(cache_path: Path) -> bytes | None:
    if not cache_path.exists():
        return None
    try:
        st = cache_path.stat()
        if st.st_size < 188:
            return None
        os.utime(cache_path, None)
        data = cache_path.read_bytes()
        if data and data[0] == 0x47:
            _ram_put(str(cache_path), data)
            return data
    except OSError:
        return None
    return None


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
    media_kind: str = "av",
) -> bytes | None:
    """Return cached MPEG-TS segment (RAM -> Disk -> Continuous FFmpeg HLS Producer -> Single-Seg Fallback)."""
    mk = media_kind if media_kind in HLS_VALID_MEDIA_KINDS else "av"
    eff_a = 0 if mk == "v" else max(0, int(audio_idx))
    eff_sub = -1 if mk == "a" else int(burn_sub)
    cache_path = _seg_cache_path(short_code, eff_a, seg_idx, force_v=force_v, burn_sub=eff_sub, media_kind=mk)
    ram_key = str(cache_path)
    stream_key = f"stream:{short_code}:{mk}:{eff_a}:{int(bool(force_v))}:{eff_sub}"

    active_r = _CONTINUOUS_RUNNERS.get(stream_key)
    if active_r:
        active_r["last_touch"] = time.monotonic()

    data = _ram_get(ram_key)
    if data is not None:
        return data

    data = _read_ready_segment(cache_path)
    if data is not None:
        return data

    runner = await _ensure_continuous_runner(
        stream_key=stream_key,
        short_code=short_code,
        audio_idx=eff_a,
        start_seg=seg_idx,
        total_duration=total_duration,
        src_url=src_url,
        fdoc=fdoc,
        force_v=force_v,
        burn_sub=eff_sub,
        media_kind=mk,
    )
    if runner:
        proc = runner.get("proc")
        deadline = time.monotonic() + 35.0
        while time.monotonic() < deadline:
            runner["last_touch"] = time.monotonic()
            data = _read_ready_segment(cache_path)
            if data is not None:
                return data
            if proc and proc.returncode is not None:
                data = _read_ready_segment(cache_path)
                if data is not None:
                    return data
                break
            await asyncio.sleep(0.08)

    lock = _get_lock(ram_key)
    async with lock:
        data = _ram_get(ram_key) or _read_ready_segment(cache_path)
        if data is not None:
            return data
        start_sec, seg_dur = get_hls_segment_window(seg_idx, total_duration)
        return await _build_single_segment_fallback(
            cache_path=cache_path,
            src_url=src_url,
            audio_idx=eff_a,
            seg_idx=seg_idx,
            start_sec=start_sec,
            seg_dur=seg_dur,
            fdoc=fdoc,
            burn_sub=eff_sub,
            media_kind=mk,
        )
