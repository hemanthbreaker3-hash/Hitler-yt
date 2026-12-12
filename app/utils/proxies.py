from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import logging
import re
import socket
import struct
import time
from typing import Any
from urllib.parse import unquote, urlparse

def _get_db():
    from app.database.connection import db
    return db

logger = logging.getLogger(__name__)

# Telegram DC2 IPv4 endpoint used to verify that a proxy can actually tunnel MTProto/HTTPS traffic.
TELEGRAM_TEST_HOST = "149.154.167.50"
TELEGRAM_TEST_PORT = 443

_VALID_SCHEMES = {"socks5", "socks5h", "socks4", "socks4a", "http", "https"}


def _normalize_scheme(raw: str) -> str:
    s = (raw or "").strip().lower()
    if s == "socks5h":
        return "socks5"
    if s == "socks4a":
        return "socks4"
    if s == "https":
        return "http"
    return s


def _make_proxy_id(scheme: str, hostname: str, port: int, username: str, password: str) -> str:
    raw = f"{scheme}://{hostname.lower()}:{int(port)}|{username}|{password}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def mask_proxy_display(proxy: dict[str, Any]) -> str:
    scheme = proxy.get("scheme") or "socks5"
    host = proxy.get("hostname") or ""
    port = proxy.get("port") or 0
    user = proxy.get("username") or ""
    pw = proxy.get("password") or ""
    if user:
        auth = f"{user}:**@" if pw else f"{user}@"
    else:
        auth = ""
    return f"{scheme}://{auth}{host}:{port}"


def to_pyrogram_proxy(proxy: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "scheme": _normalize_scheme(str(proxy.get("scheme") or "socks5")),
        "hostname": str(proxy.get("hostname") or "").strip(),
        "port": int(proxy.get("port") or 0),
    }
    user = str(proxy.get("username") or "").strip()
    pw = str(proxy.get("password") or "").strip()
    if user:
        out["username"] = user
    if pw:
        out["password"] = pw
    return out


def parse_proxy_line(raw_line: str) -> dict[str, Any] | None:
    """Parse a single proxy string in URL, host:port, host:port:user:pass, or user:pass@host:port format."""
    line = (raw_line or "").strip().strip("`'\",;")
    if not line or line.startswith("#") or line.startswith("//"):
        return None

    scheme = "socks5"
    scheme_explicit = False
    hostname = ""
    port_str = ""
    username = ""
    password = ""

    # Case 1: URL with :// (handles socks5://user:pass@host:port, socks5://host:port, and socks5://host:port:user:pass)
    if "://" in line:
        raw_scheme, rest = line.split("://", 1)
        norm = _normalize_scheme(raw_scheme)
        if norm not in _VALID_SCHEMES:
            return None
        scheme = norm
        scheme_explicit = True
        rest = rest.strip().rstrip("/")

        # Check for scheme://host:port:user:pass (no @)
        if "@" not in rest and rest.count(":") == 3:
            parts = rest.split(":", 3)
            hostname, port_str, username, password = parts[0], parts[1], parts[2], parts[3]
        else:
            parsed = urlparse(f"{scheme}://{rest}")
            hostname = parsed.hostname or ""
            try:
                port_val = parsed.port
            except ValueError:
                return None
            if not port_val:
                return None
            port_str = str(port_val)
            username = unquote(parsed.username or "")
            password = unquote(parsed.password or "")
    else:
        # Case 2: Optional leading scheme: (e.g. socks5:host:port or socks5:host:port:user:pass)
        lower_line = line.lower()
        for prefix in ("socks5h:", "socks5:", "socks4a:", "socks4:", "https:", "http:"):
            if lower_line.startswith(prefix):
                scheme = _normalize_scheme(prefix[:-1])
                scheme_explicit = True
                line = line[len(prefix):].lstrip("/")
                break

        # Case 3: user:pass@host:port or user@host:port
        if "@" in line:
            auth_part, host_part = line.rsplit("@", 1)
            if ":" in auth_part:
                username, password = auth_part.split(":", 1)
            else:
                username = auth_part
            # Handle [ipv6]:port or host:port
            if host_part.startswith("[") and "]:" in host_part:
                hostname, port_str = host_part[1:].split("]:", 1)
            elif ":" in host_part:
                hostname, port_str = host_part.rsplit(":", 1)
            else:
                return None
        else:
            # Case 4: [ipv6]:port
            if line.startswith("[") and "]:" in line:
                hostname, tail = line[1:].split("]:", 1)
                if ":" in tail:
                    tail_parts = tail.split(":", 2)
                    port_str = tail_parts[0]
                    if len(tail_parts) >= 2:
                        username = tail_parts[1]
                    if len(tail_parts) >= 3:
                        password = tail_parts[2]
                else:
                    port_str = tail
            else:
                parts = line.split(":")
                if len(parts) == 2:
                    hostname, port_str = parts[0], parts[1]
                elif len(parts) == 4:
                    hostname, port_str, username, password = parts[0], parts[1], parts[2], parts[3]
                elif len(parts) > 4:
                    # Password itself might contain ':' -> host:port:user:pass_with_colons
                    hostname, port_str, username, password = parts[0], parts[1], parts[2], ":".join(parts[3:])
                else:
                    return None

    hostname = (hostname or "").strip().strip("[]")
    port_str = (port_str or "").strip()
    if not hostname or not port_str.isdigit():
        return None
    port = int(port_str)
    if port < 1 or port > 65535:
        return None

    # Reject obvious non-host junk
    if any(ch.isspace() for ch in hostname) or "." not in hostname and ":" not in hostname and hostname.lower() != "localhost":
        return None

    username = username.strip()
    password = password.strip()
    return {
        "proxy_id": _make_proxy_id(scheme, hostname, port, username, password),
        "scheme": scheme,
        "scheme_explicit": scheme_explicit,
        "hostname": hostname,
        "port": port,
        "username": username,
        "password": password,
    }


def parse_proxies_bulk(raw_text: str) -> list[dict[str, Any]]:
    """Extract and deduplicate unlimited proxies from bulk text or file contents."""
    if not raw_text:
        return []
    seen: set[str] = set()
    results: list[dict[str, Any]] = []

    for line in raw_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # Support comma/semicolon/whitespace separated tokens on the same line
        tokens = re.split(r"[\s,;]+", line)
        for tok in tokens:
            parsed = parse_proxy_line(tok)
            if not parsed:
                continue
            dedup_key = f"{parsed['scheme']}|{parsed['hostname'].lower()}|{parsed['port']}|{parsed['username']}|{parsed['password']}"
            if dedup_key not in seen:
                seen.add(dedup_key)
                results.append(parsed)
    return results


async def _test_socks5(
    host: str,
    port: int,
    target_ip: str,
    target_port: int,
    username: str,
    password: str,
    timeout: float,
) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    try:
        has_auth = bool(username or password)
        greeting = b"\x05\x02\x00\x02" if has_auth else b"\x05\x01\x00"
        writer.write(greeting)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        resp = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        if resp[0] != 5:
            raise ConnectionError("Invalid SOCKS5 greeting version")
        method = resp[1]
        if method == 0xFF:
            raise PermissionError("SOCKS5 proxy rejected auth methods")
        if method == 0x02:
            if not has_auth:
                raise PermissionError("SOCKS5 proxy requires username/password")
            u_bytes = username.encode("utf-8")[:255]
            p_bytes = password.encode("utf-8")[:255]
            auth_pkt = bytes([1, len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes
            writer.write(auth_pkt)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            auth_resp = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
            if auth_resp[1] != 0:
                raise PermissionError("SOCKS5 authentication failed")
        elif method != 0x00:
            raise ConnectionError(f"Unsupported SOCKS5 auth method: {method}")

        req = b"\x05\x01\x00\x01" + socket.inet_aton(target_ip) + struct.pack("!H", target_port)
        writer.write(req)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        conn_resp = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if conn_resp[1] != 0:
            raise ConnectionError(f"SOCKS5 CONNECT failed with code {conn_resp[1]}")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _test_socks4(
    host: str,
    port: int,
    target_ip: str,
    target_port: int,
    username: str,
    timeout: float,
) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    try:
        uid = (username or "").encode("utf-8")
        pkt = b"\x04\x01" + struct.pack("!H", target_port) + socket.inet_aton(target_ip) + uid + b"\x00"
        writer.write(pkt)
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        resp = await asyncio.wait_for(reader.readexactly(8), timeout=timeout)
        if resp[1] != 0x5A:
            raise ConnectionError(f"SOCKS4 CONNECT rejected with code {resp[1]}")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _test_http_connect(
    host: str,
    port: int,
    target_ip: str,
    target_port: int,
    username: str,
    password: str,
    timeout: float,
) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    try:
        headers = [
            f"CONNECT {target_ip}:{target_port} HTTP/1.1",
            f"Host: {target_ip}:{target_port}",
        ]
        if username or password:
            creds = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {creds}")
        req = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii")
        writer.write(req)
        await asyncio.wait_for(writer.drain(), timeout=timeout)

        status_line = await asyncio.wait_for(reader.readline(), timeout=timeout)
        decoded = status_line.decode("latin-1", errors="ignore").strip()
        if not decoded.startswith("HTTP/") or " 200" not in decoded:
            raise ConnectionError(f"HTTP CONNECT failed: {decoded or 'empty response'}")
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _run_single_scheme_check(proxy: dict[str, Any], scheme: str, timeout: float) -> None:
    host = str(proxy["hostname"])
    port = int(proxy["port"])
    user = str(proxy.get("username") or "")
    pw = str(proxy.get("password") or "")
    if scheme == "socks5":
        await _test_socks5(host, port, TELEGRAM_TEST_HOST, TELEGRAM_TEST_PORT, user, pw, timeout)
    elif scheme == "socks4":
        await _test_socks4(host, port, TELEGRAM_TEST_HOST, TELEGRAM_TEST_PORT, user, timeout)
    elif scheme == "http":
        await _test_http_connect(host, port, TELEGRAM_TEST_HOST, TELEGRAM_TEST_PORT, user, pw, timeout)
    else:
        raise ValueError(f"Unsupported proxy scheme: {scheme}")


async def verify_proxy(proxy: dict[str, Any], timeout: float = 6.0) -> tuple[bool, dict[str, Any], str]:
    """Verify a proxy can tunnel TCP traffic to Telegram DC2."""
    schemes_to_try = [proxy["scheme"]] if proxy.get("scheme_explicit") else ["socks5", "http"]
    last_err = "connection failed"
    for cand_scheme in schemes_to_try:
        t0 = time.monotonic()
        try:
            await _run_single_scheme_check(proxy, cand_scheme, timeout)
            latency_ms = max(1, int((time.monotonic() - t0) * 1000))
            verified = dict(proxy)
            verified["scheme"] = cand_scheme
            verified["proxy_id"] = _make_proxy_id(
                cand_scheme,
                verified["hostname"],
                int(verified["port"]),
                verified.get("username", ""),
                verified.get("password", ""),
            )
            verified["latency_ms"] = latency_ms
            return True, verified, "ok"
        except Exception as exc:
            last_err = str(exc) or type(exc).__name__

    return False, proxy, last_err


async def verify_proxies_batch(
    proxies: list[dict[str, Any]],
    concurrency: int = 40,
    timeout: float = 6.0,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """Verify unlimited proxies concurrently; return (working, failed_with_reason)."""
    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def _worker(item: dict[str, Any]):
        async with sem:
            return await verify_proxy(item, timeout=timeout)

    results = await asyncio.gather(*(_worker(p) for p in proxies), return_exceptions=True)
    working: list[dict[str, Any]] = []
    failed: list[tuple[dict[str, Any], str]] = []
    seen_working_ids: set[str] = set()

    for idx, res in enumerate(results):
        if isinstance(res, Exception):
            failed.append((proxies[idx], str(res)))
            continue
        ok, item, reason = res
        if ok:
            pid = item["proxy_id"]
            if pid not in seen_working_ids:
                seen_working_ids.add(pid)
                working.append(item)
        else:
            failed.append((item, reason))

    working.sort(key=lambda p: p.get("latency_ms", 999999))
    return working, failed


async def save_working_proxies(working: list[dict[str, Any]], added_by: int | None = None) -> tuple[int, int]:
    """Upsert verified working proxies into MongoDB _get_db().streaming_proxies. Returns (added, updated)."""
    if not working:
        return 0, 0
    await _get_db().streaming_proxies.create_index("proxy_id", unique=True)
    now = datetime.datetime.now(datetime.timezone.utc)
    added = 0
    updated = 0
    for item in working:
        doc = {
            "proxy_id": item["proxy_id"],
            "scheme": _normalize_scheme(item["scheme"]),
            "hostname": item["hostname"],
            "port": int(item["port"]),
            "username": item.get("username", ""),
            "password": item.get("password", ""),
            "latency_ms": int(item.get("latency_ms", 0)),
            "status": "working",
            "last_checked": now,
            "updated_at": now,
        }
        if added_by is not None:
            doc["added_by"] = added_by
        res = await _get_db().streaming_proxies.update_one(
            {"proxy_id": doc["proxy_id"]},
            {"$set": doc, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        if res.upserted_id is not None:
            added += 1
        else:
            updated += 1
    return added, updated


async def delete_proxies(proxies: list[dict[str, Any]]) -> int:
    """Delete non-working proxies from MongoDB _get_db().streaming_proxies."""
    if not proxies:
        return 0
    ids = [str(p["proxy_id"]) for p in proxies if p.get("proxy_id")]
    if not ids:
        return 0
    res = await _get_db().streaming_proxies.delete_many({"proxy_id": {"$in": ids}})
    return int(res.deleted_count)


async def list_working_proxies() -> list[dict[str, Any]]:
    """Return all stored working proxies sorted by lowest latency."""
    try:
        cursor = _get_db().streaming_proxies.find({}).sort("latency_ms", 1)
        return [doc async for doc in cursor]
    except Exception as exc:
        logger.warning("Could not list streaming proxies from MongoDB: %s", exc)
        return []


async def prune_dead_proxies(timeout: float = 6.0) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """Re-verify all stored proxies and immediately delete any non-working ones from MongoDB."""
    stored = await list_working_proxies()
    if not stored:
        return [], []
    for p in stored:
        p["scheme_explicit"] = True
    working, failed = await verify_proxies_batch(stored, concurrency=40, timeout=timeout)
    if failed:
        await delete_proxies([item for item, _ in failed])
    if working:
        await save_working_proxies(working)
    return working, failed


async def clear_all_proxies() -> int:
    """Delete all stored streaming proxies from MongoDB."""
    res = await _get_db().streaming_proxies.delete_many({})
    return int(res.deleted_count)
