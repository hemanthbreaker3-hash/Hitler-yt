"""Track probe via Range-assisted ffprobe (full duration + all tracks) with Telegram fallback."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import tempfile
import traceback

logger = logging.getLogger(__name__)
PROBE_DOWNLOAD_SIZE = 5 * 1024 * 1024


def _parse_tag_duration(val) -> float:
    """Parse MKV/Matroska tag duration strings like '01:24:10.500000000' or numeric seconds."""
    if not val:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val) if float(val) > 0 else 0.0
    s = str(val).strip()
    try:
        v = float(s)
        return v if v > 0 else 0.0
    except ValueError:
        pass
    m = re.match(r"^(\d+):(\d{2}):(\d{2})(?:\.(\d+))?$", s)
    if m:
        h, mn, sc, frac = m.groups()
        return int(h) * 3600 + int(mn) * 60 + int(sc) + (float("0." + frac) if frac else 0.0)
    return 0.0


async def probe_tracks_from_url(stream_url: str, fallback_duration: float = 0.0) -> dict:
    """Fast HTTP 206 Range-assisted ffprobe that reads head + tail (MP4 moov / MKV Cues) for exact full duration."""
    cmd = [
        "ffprobe", "-v", "quiet",
        "-probesize", "10000000",
        "-analyzeduration", "5000000",
        "-print_format", "json",
        "-show_streams", "-show_format",
        "-seekable", "1",
        stream_url,
    ]
    try:
        result = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=25.0, check=False
        )
    except Exception as e:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "duration": float(fallback_duration or 0.0),
            "error": f"ffprobe url failed: {e}",
        }
    if result.returncode != 0 or not result.stdout:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "duration": float(fallback_duration or 0.0),
            "error": f"ffprobe url error: {result.stderr.decode(errors='replace').strip()}",
        }
    try:
        probe_data = json.loads(result.stdout.decode(errors="replace"))
    except json.JSONDecodeError:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "duration": float(fallback_duration or 0.0),
            "error": "Failed to parse ffprobe url output",
        }
    return _parse_probe_data(probe_data, fallback_duration=fallback_duration)


async def probe_tracks(client, message, file_size: int, local_stream_url: str | None = None) -> dict:
    tg_dur = 0.0
    try:
        media_obj = getattr(message, "video", None) or getattr(message, "audio", None)
        if media_obj and getattr(media_obj, "duration", None):
            tg_dur = float(media_obj.duration)
    except Exception:
        tg_dur = 0.0

    # Primary: HTTP Range-assisted ffprobe (gets true full duration & tail moov atoms without downloading whole file)
    if local_stream_url:
        try:
            url_res = await probe_tracks_from_url(local_stream_url, fallback_duration=tg_dur)
            if not url_res.get("error") and (url_res.get("video_tracks") or url_res.get("audio_tracks")):
                return url_res
        except Exception as e:
            logger.debug("URL ffprobe fallback triggered: %s", e)

    temp_path = None
    try:
        fd, temp_path = tempfile.mkstemp(suffix=".bin")
        os.close(fd)
        probe_size = min(PROBE_DOWNLOAD_SIZE, file_size)
        downloaded = 0

        with open(temp_path, "wb") as f:
            async for chunk in client.stream_media(message, offset=0, limit=probe_size):
                if not chunk:
                    continue
                data = bytes(chunk)
                f.write(data)
                downloaded += len(data)
                if downloaded >= probe_size:
                    break

        logger.info("Downloaded %sKB for probing", downloaded / 1024)
        if downloaded == 0:
            return {
                "video_tracks": [],
                "audio_tracks": [],
                "subtitle_tracks": [],
                "has_multiple_audio": False,
                "duration": tg_dur,
                "error": "Downloaded 0 bytes from Telegram",
            }
        return await _run_ffprobe(temp_path, fallback_duration=tg_dur)
    except Exception as e:
        logger.error("Track probing failed: %s\n%s", e, traceback.format_exc())
        return {
            "video_tracks": [],
            "audio_tracks": [],
            "subtitle_tracks": [],
            "has_multiple_audio": False,
            "duration": tg_dur,
            "error": f"{type(e).__name__}: {e}",
        }
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except Exception:
                pass


async def _run_ffprobe(file_path: str, fallback_duration: float = 0.0) -> dict:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", file_path]
    try:
        result = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=30.0, check=False
        )
    except Exception as e:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "duration": float(fallback_duration or 0.0),
            "error": f"ffprobe execution failed: {e}",
        }
    if result.returncode != 0:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "duration": float(fallback_duration or 0.0),
            "error": f"ffprobe error: {result.stderr.decode(errors='replace').strip()}",
        }
    try:
        probe_data = json.loads(result.stdout.decode(errors="replace"))
    except json.JSONDecodeError:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "duration": float(fallback_duration or 0.0),
            "error": "Failed to parse ffprobe output",
        }
    return _parse_probe_data(probe_data, fallback_duration=fallback_duration)


_BITMAP_SUB_CODECS = frozenset({
    "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "vobsub",
    "dvb_subtitle", "dvbsub", "xsub", "hdmv_text_subtitle",
})
_IMAGE_COVER_CODECS = frozenset({"mjpeg", "png", "bmp", "gif", "webp", "tiff"})


def _parse_probe_data(probe_data: dict, fallback_duration: float = 0.0) -> dict:
    video_tracks, cover_tracks, audio_tracks, subtitle_tracks = [], [], [], []
    audio_index = 0
    sub_index = 0
    best_dur = 0.0
    try:
        best_dur = max(best_dur, _parse_tag_duration((probe_data.get("format") or {}).get("duration")))
    except Exception:
        pass
    for stream in probe_data.get("streams", []):
        codec_type = stream.get("codec_type", "")
        codec_name = str(stream.get("codec_name", "unknown") or "unknown").lower()
        tags = stream.get("tags", {}) or {}
        disp = stream.get("disposition", {}) or {}
        language = tags.get("language") or tags.get("LANGUAGE") or "und"
        title = tags.get("title") or tags.get("TITLE") or ""
        best_dur = max(
            best_dur,
            _parse_tag_duration(stream.get("duration")),
            _parse_tag_duration(tags.get("DURATION") or tags.get("duration")),
        )
        if codec_type == "video":
            pix_fmt = str(stream.get("pix_fmt", "") or "").lower()
            profile = str(stream.get("profile", "") or "")
            color_trc = str(stream.get("color_transfer", "") or "").lower()
            color_space = str(stream.get("color_space", "") or "").lower()
            field_order = str(stream.get("field_order", "") or "").lower()
            is_attached = bool(disp.get("attached_pic")) or (codec_name in _IMAGE_COVER_CODECS)
            bit_depth = 12 if "12" in pix_fmt else (10 if ("10" in pix_fmt or "main 10" in profile.lower() or "high 10" in profile.lower()) else 8)
            is_hdr = bool(
                any(k in color_trc for k in ("smpte2084", "arib-std-b67", "pq", "hlg"))
                or "bt2020" in color_space
            )
            is_interlaced = field_order in ("tt", "bb", "tb", "bt")
            v_item = {
                "index": stream.get("index", 0),
                "codec": codec_name,
                "pix_fmt": pix_fmt,
                "profile": profile,
                "bit_depth": bit_depth,
                "is_hdr": is_hdr,
                "is_interlaced": is_interlaced,
                "field_order": field_order,
                "color_space": color_space,
                "color_transfer": color_trc,
                "width": stream.get("width", 0),
                "height": stream.get("height", 0),
                "fps": _parse_fps(stream.get("r_frame_rate", "0/1")),
                "language": language,
                "title": title,
                "is_universal_h264": bool(
                    codec_name in ("h264", "avc", "avc1")
                    and bit_depth == 8
                    and pix_fmt in ("yuv420p", "yuvj420p", "")
                    and not is_interlaced
                ),
            }
            if is_attached:
                cover_tracks.append(v_item)
            else:
                video_tracks.append(v_item)
        elif codec_type == "audio":
            ch = int(stream.get("channels", 2) or 2)
            audio_tracks.append({
                "index": stream.get("index", 0),
                "audio_index": audio_index,
                "codec": codec_name,
                "channels": ch,
                "is_surround": ch > 2,
                "is_browser_safe": bool(codec_name in ("aac", "mp3") and ch <= 2),
                "is_default": bool(disp.get("default")),
                "channel_layout": stream.get("channel_layout", ""),
                "sample_rate": stream.get("sample_rate", ""),
                "bit_rate": stream.get("bit_rate", ""),
                "language": language,
                "title": title,
                "label": _build_audio_label(language, title, stream),
            })
            audio_index += 1
        elif codec_type == "subtitle":
            is_bitmap = codec_name in _BITMAP_SUB_CODECS
            subtitle_tracks.append({
                "index": stream.get("index", 0),
                "sub_index": sub_index,
                "codec": codec_name,
                "is_bitmap": is_bitmap,
                "is_ass": codec_name in ("ass", "ssa"),
                "is_default": bool(disp.get("default")),
                "is_forced": bool(disp.get("forced")),
                "language": language,
                "title": title,
            })
            sub_index += 1
    if not video_tracks and cover_tracks:
        video_tracks = cover_tracks
    if fallback_duration and float(fallback_duration) > best_dur:
        best_dur = float(fallback_duration)
    return {
        "probe_version": 4,
        "duration": round(best_dur, 3),
        "video_tracks": video_tracks,
        "audio_tracks": audio_tracks,
        "subtitle_tracks": subtitle_tracks,
        "has_multiple_audio": len(audio_tracks) > 1,
    }

def _build_audio_label(language: str, title: str, stream: dict) -> str:
    """Return ONLY the clean audio language name (no title, codec, channels, or extras)."""
    lang_map = {
        "te": "Telugu", "tel": "Telugu", "telugu": "Telugu",
        "ta": "Tamil", "tam": "Tamil", "tamil": "Tamil",
        "hi": "Hindi", "hin": "Hindi", "hindi": "Hindi",
        "en": "English", "eng": "English", "english": "English",
        "kn": "Kannada", "kan": "Kannada", "kannada": "Kannada",
        "ml": "Malayalam", "mal": "Malayalam", "malayalam": "Malayalam",
        "mr": "Marathi", "mar": "Marathi", "marathi": "Marathi",
        "bn": "Bengali", "ben": "Bengali", "bengali": "Bengali",
        "gu": "Gujarati", "guj": "Gujarati", "gujarati": "Gujarati",
        "pa": "Punjabi", "pan": "Punjabi", "punjabi": "Punjabi",
        "or": "Odia", "ori": "Odia", "odia": "Odia", "oriya": "Odia",
        "ur": "Urdu", "urd": "Urdu", "urdu": "Urdu",
        "as": "Assamese", "asm": "Assamese", "assamese": "Assamese",
        "bho": "Bhojpuri", "bhojpuri": "Bhojpuri",
        "ja": "Japanese", "jpn": "Japanese", "japanese": "Japanese",
        "ko": "Korean", "kor": "Korean", "korean": "Korean",
        "zh": "Chinese", "zho": "Chinese", "chi": "Chinese", "chinese": "Chinese",
        "es": "Spanish", "spa": "Spanish", "spanish": "Spanish",
        "fr": "French", "fra": "French", "fre": "French", "french": "French",
        "de": "German", "deu": "German", "ger": "German", "german": "German",
        "it": "Italian", "ita": "Italian", "italian": "Italian",
        "pt": "Portuguese", "por": "Portuguese", "portuguese": "Portuguese",
        "ru": "Russian", "rus": "Russian", "russian": "Russian",
        "ar": "Arabic", "ara": "Arabic", "arabic": "Arabic",
        "id": "Indonesian", "ind": "Indonesian", "indonesian": "Indonesian",
        "th": "Thai", "tha": "Thai", "thai": "Thai",
        "vi": "Vietnamese", "vie": "Vietnamese", "vietnamese": "Vietnamese",
        "tr": "Turkish", "tur": "Turkish", "turkish": "Turkish",
        "nl": "Dutch", "nld": "Dutch", "dut": "Dutch", "dutch": "Dutch",
        "pl": "Polish", "pol": "Polish", "polish": "Polish",
        "uk": "Ukrainian", "ukr": "Ukrainian", "ukrainian": "Ukrainian",
    }
    raw_lang = (language or "").strip().lower()
    base_lang = raw_lang.split("-")[0].split("_")[0]
    if raw_lang in lang_map:
        return lang_map[raw_lang]
    if base_lang in lang_map:
        return lang_map[base_lang]
    # Try detecting a known language word inside title when language tag is und/missing
    t_low = (title or "").strip().lower()
    if t_low:
        for kw, nice in lang_map.items():
            if len(kw) >= 4 and kw in t_low:
                return nice
    if base_lang and base_lang not in ("und", "unknown", "none", "mul"):
        return base_lang.upper()
    return "Audio"

def _parse_fps(fps_str: str) -> float:
    try:
        if "/" in fps_str:
            num, den = fps_str.split("/")
            return round(float(num) / float(den), 2)
        return float(fps_str)
    except (ValueError, ZeroDivisionError):
        return 0.0
