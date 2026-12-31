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
_PROBE_SEM = asyncio.Semaphore(3)  # Cap concurrent ffprobe processes on VPS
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
        "ffprobe", "-v", "quiet", "-threads", "1",
        "-print_format", "json",
        "-show_streams", "-show_format",
        "-probesize", "10000000",
        "-analyzeduration", "6000000",
        "-seekable", "1",
    ]
    if str(stream_url).startswith(("http://", "https://")):
        cmd += [
            "-user_agent", "Mozilla/5.0",
            "-reconnect", "1", "-reconnect_streamed", "1",
            "-reconnect_on_network_error", "1", "-reconnect_delay_max", "2",
        ]
    cmd.append(stream_url)
    try:
        async with _PROBE_SEM:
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
    cmd = ["ffprobe", "-v", "quiet", "-threads", "1", "-print_format", "json", "-show_streams", "-show_format", file_path]
    try:
        async with _PROBE_SEM:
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


def _parse_probe_data(probe_data: dict, fallback_duration: float = 0.0) -> dict:
    video_tracks, audio_tracks, subtitle_tracks = [], [], []
    audio_index = 0
    best_dur = 0.0
    try:
        best_dur = max(best_dur, _parse_tag_duration((probe_data.get("format") or {}).get("duration")))
    except Exception:
        pass
    for stream in probe_data.get("streams", []):
        codec_type = stream.get("codec_type", "")
        tags = stream.get("tags", {}) or {}
        language = tags.get("language", "und")
        title = tags.get("title", "")
        best_dur = max(
            best_dur,
            _parse_tag_duration(stream.get("duration")),
            _parse_tag_duration(tags.get("DURATION") or tags.get("duration")),
        )
        if codec_type == "video":
            video_tracks.append({
                "index": stream.get("index", 0),
                "codec": stream.get("codec_name", "unknown"),
                "pix_fmt": stream.get("pix_fmt", ""),
                "profile": stream.get("profile", ""),
                "width": stream.get("width", 0),
                "height": stream.get("height", 0),
                "fps": _parse_fps(stream.get("r_frame_rate", "0/1")),
                "language": language,
                "title": title,
            })
        elif codec_type == "audio":
            audio_tracks.append({
                "index": stream.get("index", 0),
                "audio_index": audio_index,
                "codec": stream.get("codec_name", "unknown"),
                "channels": stream.get("channels", 2),
                "channel_layout": stream.get("channel_layout", ""),
                "sample_rate": stream.get("sample_rate", ""),
                "bit_rate": stream.get("bit_rate", ""),
                "language": language,
                "title": title,
                "label": _build_audio_label(language, title, stream),
            })
            audio_index += 1
        elif codec_type == "subtitle":
            subtitle_tracks.append({
                "index": stream.get("index", 0),
                "codec": stream.get("codec_name", "unknown"),
                "language": language,
                "title": title,
            })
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


_LANG_MAP = {
    "te": "Telugu", "tel": "Telugu", "telugu": "Telugu",
    "ta": "Tamil", "tam": "Tamil", "tamil": "Tamil",
    "hi": "Hindi", "hin": "Hindi", "hindi": "Hindi",
    "en": "English", "eng": "English", "english": "English",
    "kn": "Kannada", "kan": "Kannada", "kannada": "Kannada",
    "ml": "Malayalam", "mal": "Malayalam", "malayalam": "Malayalam",
    "mr": "Marathi", "mar": "Marathi", "marathi": "Marathi",
    "bn": "Bengali", "ben": "Bengali", "bengali": "Bengali", "bangla": "Bengali",
    "gu": "Gujarati", "guj": "Gujarati", "gujarati": "Gujarati",
    "pa": "Punjabi", "pan": "Punjabi", "pun": "Punjabi", "punjabi": "Punjabi",
    "or": "Odia", "ori": "Odia", "odia": "Odia", "oriya": "Odia",
    "ur": "Urdu", "urd": "Urdu", "urdu": "Urdu",
    "as": "Assamese", "asm": "Assamese", "assamese": "Assamese",
    "bho": "Bhojpuri", "bhojpuri": "Bhojpuri",
    "ja": "Japanese", "jpn": "Japanese", "jap": "Japanese", "japanese": "Japanese",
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
_TITLE_LANG_RE = re.compile(
    r"\b(" + "|".join(sorted((k for k in _LANG_MAP if len(k) >= 3), key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)


def _build_audio_label(language: str, title: str, stream: dict) -> str:
    """Return ONLY the clean audio language name (no title, codec, channels, or extras)."""
    raw_lang = (language or "").strip().lower()
    base_lang = raw_lang.split("-")[0].split("_")[0]
    if raw_lang in _LANG_MAP:
        return _LANG_MAP[raw_lang]
    if base_lang in _LANG_MAP:
        return _LANG_MAP[base_lang]
    # Detect known language names or 3-letter ISO codes inside track title (e.g. "TEL 5.1", "[HIN]", "Telugu")
    t_str = (title or "").strip()
    if t_str:
        m = _TITLE_LANG_RE.search(t_str)
        if m:
            hit = m.group(1).lower()
            if hit in _LANG_MAP:
                return _LANG_MAP[hit]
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
