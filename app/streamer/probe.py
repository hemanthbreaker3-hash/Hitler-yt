"""Track probe via ffprobe on a partial download from Telegram (cbgram)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import tempfile
import traceback

logger = logging.getLogger(__name__)
PROBE_DOWNLOAD_SIZE = 5 * 1024 * 1024


async def probe_tracks(client, message, file_size: int) -> dict:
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
                "error": "Downloaded 0 bytes from Telegram",
            }
        return await _run_ffprobe(temp_path)
    except Exception as e:
        logger.error("Track probing failed: %s\n%s", e, traceback.format_exc())
        return {
            "video_tracks": [],
            "audio_tracks": [],
            "subtitle_tracks": [],
            "has_multiple_audio": False,
            "error": f"{type(e).__name__}: {e}",
        }
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except Exception:
                pass


async def _run_ffprobe(file_path: str) -> dict:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", file_path]
    try:
        result = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, timeout=30.0, check=False
        )
    except Exception as e:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "error": f"ffprobe execution failed: {e}",
        }
    if result.returncode != 0:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False,
            "error": f"ffprobe error: {result.stderr.decode(errors='replace').strip()}",
        }
    try:
        probe_data = json.loads(result.stdout.decode(errors="replace"))
    except json.JSONDecodeError:
        return {
            "video_tracks": [], "audio_tracks": [], "subtitle_tracks": [],
            "has_multiple_audio": False, "error": "Failed to parse ffprobe output",
        }
    return _parse_probe_data(probe_data)


def _parse_probe_data(probe_data: dict) -> dict:
    video_tracks, audio_tracks, subtitle_tracks = [], [], []
    audio_index = 0
    for stream in probe_data.get("streams", []):
        codec_type = stream.get("codec_type", "")
        tags = stream.get("tags", {}) or {}
        language = tags.get("language", "und")
        title = tags.get("title", "")
        if codec_type == "video":
            video_tracks.append({
                "index": stream.get("index", 0),
                "codec": stream.get("codec_name", "unknown"),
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
    fmt_dur = 0.0
    try:
        fmt_dur = float((probe_data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        fmt_dur = 0.0
    return {
        "probe_version": 2,
        "duration": fmt_dur,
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
