"""CDN headers, HMAC-SHA256 expiring stream tokens, and DRM-ready config helpers."""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from typing import Dict, Optional, Tuple


def _get_signing_secret() -> bytes:
    raw = (
        os.getenv("STREAM_SIGNING_SECRET")
        or os.getenv("SECRET_KEY")
        or os.getenv("BOT_TOKEN")
        or "hitler-yt-default-stream-secret"
    )
    return hashlib.sha256(f"stream-hmac-v1:{raw}".encode("utf-8")).digest()


def is_signing_required() -> bool:
    return str(os.getenv("STREAM_SIGNING_REQUIRED", "0")).strip().lower() in ("1", "true", "yes", "on")


def get_cdn_base_url() -> str:
    return str(os.getenv("CDN_BASE_URL", "") or "").strip().rstrip("/")


def get_drm_config() -> Dict[str, object]:
    """Expose DRM capability metadata (studio Widevine/FairPlay requires external license server credentials)."""
    widevine_url = str(os.getenv("DRM_WIDEVINE_LICENSE_URL", "") or "").strip()
    fairplay_url = str(os.getenv("DRM_FAIRPLAY_LICENSE_URL", "") or "").strip()
    fairplay_cert = str(os.getenv("DRM_FAIRPLAY_CERT_URL", "") or "").strip()
    return {
        "mode": "multi-drm" if (widevine_url or fairplay_url) else "hmac-token",
        "token_signing": True,
        "widevine_configured": bool(widevine_url),
        "fairplay_configured": bool(fairplay_url),
        "widevine_license_url": widevine_url or None,
        "fairplay_license_url": fairplay_url or None,
        "fairplay_cert_url": fairplay_cert or None,
    }


def sign_stream_token(short_code: str, ttl_seconds: int = 14400) -> Tuple[int, str]:
    exp = int(time.time()) + max(60, int(ttl_seconds))
    msg = f"{short_code}:{exp}".encode("utf-8")
    sig = hmac.new(_get_signing_secret(), msg, hashlib.sha256).hexdigest()[:32]
    return exp, sig


def verify_stream_token(short_code: str, exp: Optional[str | int], sig: Optional[str]) -> bool:
    if not exp or not sig:
        return not is_signing_required()
    try:
        exp_i = int(exp)
    except Exception:
        return False
    if exp_i < int(time.time()):
        return False
    msg = f"{short_code}:{exp_i}".encode("utf-8")
    expected = hmac.new(_get_signing_secret(), msg, hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(expected, str(sig).strip())


def cdn_headers(max_age: int = 86400, s_maxage: Optional[int] = None, vary_range: bool = False) -> Dict[str, str]:
    s_age = max_age if s_maxage is None else s_maxage
    hdrs = {
        "Cache-Control": f"public, max-age={max_age}, s-maxage={s_age}, stale-while-revalidate=300",
        "CDN-Cache-Control": f"public, max-age={s_age}",
        "Cloudflare-CDN-Cache-Control": f"public, max-age={s_age}",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges, Content-Type, ETag",
        "X-Content-Type-Options": "nosniff",
    }
    return hdrs
