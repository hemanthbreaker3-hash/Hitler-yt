"""Security hardening, validation, SSRF protection, path safety, and rate limiting."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

_SHORT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{2,80}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-() \[\]]+")
_JOB_ID_RE = re.compile(r"^[a-f0-9]{24,64}$")

_EPHEMERAL_SECRET = secrets.token_hex(32)

# Paths exempt from aggressive API rate limiting so legitimate streaming/downloading never stalls
_RATE_LIMIT_EXEMPT_PREFIXES = (
    "/stream/",
    "/dl/",
    "/remux/",
    "/subtitle/",
    "/api/hls/",
    "/range/",
    "/api/stream-token/",
    "/tv/",
    "/api/main-stream/",
    "/api/tracks/",
    "/api/subtitle/",
    "/api/sub/",
    "/api/prewarm/",
    "/static/",
    "/health",
    "/api/health",
    "/pwa-",
    "/manifest",
    "/sw.js",
)

_SENSITIVE_RATE_LIMIT_RULES: list[tuple[str, int, int]] = [
    ("/api/admin/", 60, 60),
    ("/admin", 40, 60),
    ("/verify-key", 20, 60),
    ("/get-key-start", 15, 60),
    ("/api/views/", 60, 60),
]

_DEFAULT_RATE_LIMIT = (240, 60)  # requests, window seconds


def get_signing_secret() -> bytes:
    """Return stable HMAC secret derived from configured secrets (falls back safely)."""
    raw = (
        os.environ.get("DOWNLOAD_SIGNING_SECRET")
        or os.environ.get("ADMIN_PANEL_TOKEN")
        or os.environ.get("BOT_TOKEN")
        or os.environ.get("API_HASH")
        or _EPHEMERAL_SECRET
    )
    return hashlib.sha256(str(raw).encode("utf-8")).digest()


def sign_download_token(job_id: str, owner_id: str, expires_at: int) -> str:
    payload = f"{job_id}:{owner_id}:{int(expires_at)}".encode("utf-8")
    sig = hmac.new(get_signing_secret(), payload, hashlib.sha256).hexdigest()
    return f"{int(expires_at)}.{sig}"


def verify_download_token(job_id: str, owner_id: str, token: Optional[str]) -> bool:
    if not token or not job_id or not owner_id or "." not in token:
        return False
    try:
        exp_str, provided_sig = token.split(".", 1)
        exp = int(exp_str)
    except (ValueError, TypeError):
        return False
    if exp < int(time.time()):
        return False
    expected = sign_download_token(job_id, owner_id, exp)
    _, expected_sig = expected.split(".", 1)
    return hmac.compare_digest(provided_sig, expected_sig)


def validate_short_code(short_code: str) -> str:
    code = str(short_code or "").strip()
    if not _SHORT_CODE_RE.match(code) or ".." in code:
        raise HTTPException(status_code=400, detail="Invalid media identifier")
    return code


def validate_job_id(job_id: str) -> str:
    jid = str(job_id or "").strip().lower()
    if not _JOB_ID_RE.match(jid):
        raise HTTPException(status_code=400, detail="Invalid download job ID")
    return jid


def sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    base = base.replace("\x00", "").replace("..", ".")
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip(" ._")
    if not cleaned:
        return fallback
    if len(cleaned) > 180:
        stem, ext = os.path.splitext(cleaned)
        cleaned = f"{stem[:150]}{ext[:24]}"
    return cleaned


def safe_resolve_within(base_dir: Path, *parts: str) -> Path:
    """Resolve a path and guarantee it resides strictly inside base_dir."""
    base_resolved = base_dir.resolve()
    target = (base_resolved.joinpath(*parts)).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Access denied: invalid file path") from exc
    if target == base_resolved:
        raise HTTPException(status_code=403, detail="Access denied: invalid file target")
    return target


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


_CLOUD_METADATA_HOSTS = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
})


def _is_cloud_metadata_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return str(ip) in _CLOUD_METADATA_HOSTS or ip.is_link_local


def validate_external_media_url(url: str, *, allow_private: bool = False) -> str:
    """Guard against SSRF when proxying external_url entries.

    Admin-saved DB media links pass allow_private=True so same-VPS, DuckDNS,
    Docker, or CGNAT (100.64.0.0/10) download hosts never trigger a false
    HTTP 403 ("Access Expired" in Movi Player), while cloud metadata endpoints
    and non-HTTP(S) schemes remain strictly blocked.
    """
    raw = str(url or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty external URL")
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Unsupported external URL scheme")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _CLOUD_METADATA_HOSTS:
        raise HTTPException(status_code=403, detail="Blocked external host")
    if not allow_private:
        if host in ("localhost", "ip6-localhost") or host.endswith(".local") or host.endswith(".internal"):
            raise HTTPException(status_code=403, detail="Blocked internal host")
    try:
        # Check literal IP directly
        if _is_cloud_metadata_ip(host) or (not allow_private and _is_forbidden_ip(host)):
            raise HTTPException(status_code=403, detail="Blocked external IP address")
    except ValueError:
        # Domain name: verify resolved addresses
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            for info in infos:
                addr = info[4][0]
                if _is_cloud_metadata_ip(addr) or (not allow_private and _is_forbidden_ip(addr)):
                    raise HTTPException(status_code=403, detail="Blocked private network address")
        except HTTPException:
            raise
        except socket.gaierror:
            # Let upstream HTTP client handle transient DNS errors
            pass
    return raw


def get_client_ip(request: Request) -> str:
    """Extract client IP safely, preferring proxy-forwarded headers when present."""
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip().split(",")[0].strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.strip().split(",")[0].strip()
    x_real = request.headers.get("x-real-ip")
    if x_real:
        return x_real.strip()
    return request.client.host if request.client else "unknown"


def is_loopback_or_internal(request: Request) -> bool:
    """Restrict /_tgstream to loopback callers or callers presenting a valid internal token."""
    client_host = (request.client.host if request.client else "") or ""
    forwarded = request.headers.get("x-forwarded-for") or request.headers.get("cf-connecting-ip")
    # If behind a reverse proxy, a forwarded header means it came from the internet unless token matches
    internal_tok = (request.headers.get("x-internal-token") or request.query_params.get("token") or "").strip()
    expected_tok = os.environ.get("INTERNAL_STREAM_TOKEN", "").strip()
    if expected_tok and internal_tok and hmac.compare_digest(internal_tok, expected_tok):
        return True
    if not forwarded and client_host in ("127.0.0.1", "::1", "localhost", "testclient"):
        return True
    return False


def is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def hash_visitor_id(ip: str, user_agent: str, salt: str = "") -> str:
    """Privacy-preserving daily/unique visitor hash (no raw IP stored)."""
    material = f"{ip}|{user_agent[:180]}|{salt}".encode("utf-8", errors="ignore")
    return hashlib.sha256(material).hexdigest()[:24]


class BoundedSlidingRateLimiter:
    """Memory-bounded per-key sliding-window rate limiter."""

    def __init__(self, max_keys: int = 15000) -> None:
        self._max_keys = max_keys
        self._buckets: OrderedDict[str, list[float]] = OrderedDict()

    def allow(self, key: str, limit: int, window_sec: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_sec
        timestamps = self._buckets.get(key)
        if timestamps is None:
            if len(self._buckets) >= self._max_keys:
                # Evict oldest ~5% entries to keep memory bounded
                for _ in range(max(1, self._max_keys // 20)):
                    self._buckets.popitem(last=False)
            self._buckets[key] = [now]
            return True, max(0, limit - 1)
        self._buckets.move_to_end(key)
        fresh = [t for t in timestamps if t > cutoff]
        if len(fresh) >= limit:
            self._buckets[key] = fresh
            return False, 0
        fresh.append(now)
        self._buckets[key] = fresh
        return True, max(0, limit - len(fresh))


_rate_limiter = BoundedSlidingRateLimiter()


def apply_security_headers(request: Request, response) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if is_https_request(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


async def security_and_rate_limit_middleware(request: Request, call_next: Callable):
    path = request.url.path or "/"

    # Block obvious directory traversal / hidden file probing early
    if ".." in path or "/." in path or "\x00" in path:
        return JSONResponse({"detail": "Forbidden"}, status_code=403)

    # Apply rate limiting except on media/static streaming endpoints
    if request.method != "OPTIONS" and not path.startswith(_RATE_LIMIT_EXEMPT_PREFIXES):
        ip = get_client_ip(request)
        limit, window = _DEFAULT_RATE_LIMIT
        bucket_tag = "default"
        for prefix, p_limit, p_window in _SENSITIVE_RATE_LIMIT_RULES:
            if path.startswith(prefix):
                limit, window = p_limit, p_window
                bucket_tag = prefix
                break
        allowed, remaining = _rate_limiter.allow(f"{ip}:{bucket_tag}", limit, window)
        if not allowed:
            logger.warning("Rate limit exceeded for ip=%s path=%s", ip, path)
            return JSONResponse(
                {"detail": "Too many requests. Please slow down."},
                status_code=429,
                headers={"Retry-After": str(window)},
            )
    else:
        remaining = None

    response = await call_next(request)
    apply_security_headers(request, response)
    if remaining is not None:
        response.headers.setdefault("X-RateLimit-Remaining", str(remaining))
    return response
