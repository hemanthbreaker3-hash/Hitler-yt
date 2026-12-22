"""Site-wide shortener verification keys (valid for all /title/* pages until expiry)."""
import secrets, time, urllib.parse, html, re, os
from urllib.parse import quote
import httpx
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from app.database.connection import db

async def config():
    return await db.site_settings.find_one({"_id":"shortener_config"}) or {"enabled":False,"shorteners":[],"expiry_seconds":300}

_KEY_PAGE_STYLE = '''
  @import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700;800&family=Space+Grotesk:wght@600;700&display=swap');
  *{box-sizing:border-box;margin:0;padding:0}
  body{min-height:100vh;display:grid;place-items:center;background:radial-gradient(ellipse at 12% -10%,rgba(250,204,21,.07),transparent 34%),#0a0a0a;color:#f5f5f5;font:500 15px/1.55 "DM Sans",system-ui,sans-serif;padding:24px}
  main{width:min(420px,92vw);padding:30px 26px;border:1px solid #2a2a2a;border-radius:16px;background:linear-gradient(155deg,rgba(22,22,22,.98),rgba(13,13,13,.98))}
  h1{font:800 20px/1.3 "Space Grotesk",sans-serif;margin-bottom:6px;display:flex;align-items:center;gap:8px}
  p.lead{color:#9ca3af;font-size:13.5px;margin-bottom:20px}
  input{width:100%;padding:13px 14px;border-radius:10px;border:1px solid #2a2a2a;background:#141414;color:#fff;font:inherit;outline:none;transition:border-color .15s}
  input:focus{border-color:#facc15}
  button{width:100%;padding:13px 14px;margin-top:12px;border-radius:10px;border:none;cursor:pointer;background:#facc15;color:#111;font:700 14.5px "DM Sans",sans-serif;transition:background .15s,transform .15s}
  button:hover{background:#eab308;transform:translateY(-1px)}
  a.link-btn{display:block;text-align:center;margin-top:12px;padding:13px 14px;border-radius:10px;border:1px solid #2a2a2a;color:#f5f5f5;font-weight:700;transition:border-color .15s,color .15s}
  a.link-btn:hover{border-color:#facc15;color:#facc15}
  .err{color:#f87171;font-size:13px;margin-top:14px;text-align:center}
  .msg{color:#9ca3af;font-size:13px;margin-top:16px;text-align:center}
'''

PROTECTED_TITLE_PREFIX = "/title/"


def is_protected_target(target: str, hostname: str | None = None) -> bool:
    """Protect /title/*, /watch, and /watch/* pages on the website."""
    if not isinstance(target, str) or not target.startswith("/") or target.startswith("//"):
        return False
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme or parsed.netloc:
        return False
    p = parsed.path or ""
    return (
        (p.startswith("/title/") and len(p) > len("/title/"))
        or p == "/watch"
        or (p.startswith("/watch/") and len(p) > len("/watch/"))
    )


def is_protected_title_target(target: str, hostname: str | None = None) -> bool:
    return is_protected_target(target, hostname)

def _page_key_html(path, error=""):
    # Keep the exact path + query as the scope; never accept a caller-supplied external URL.
    safe_path = html.escape(path, quote=True)
    safe_error = html.escape(str(error), quote=True)
    get_key_target = urllib.parse.quote(path, safe="")
    return f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#0a0a0a"><title>Key Verification · HITLER YT</title><style>{_KEY_PAGE_STYLE}</style></head><body><main><h1>🔐 Key Verification</h1><p class="lead">This page is protected. Enter a valid access key to continue, or get one below.</p><form method="post" action="/verify-key"><input type="hidden" name="target" value="{safe_path}"/><input name="key" placeholder="Paste your key here" required autocomplete="off"/><button type="submit">Open Link</button></form><a class="link-btn" href="/get-key-start?target={get_key_target}">Get Key</a>{f'<p class="err">{safe_error}</p>' if safe_error else ''}</main></body></html>'''

def _request_origin(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc or "").split(",")[0].strip()
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _is_https_request(request: Request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").split(",")[0].strip().lower()
    return proto == "https"


def _render_shortlink_gate_html(short_url: str, token: str, target: str) -> str:
    import json as _json
    safe_short = _json.dumps(str(short_url or ""))
    safe_token = _json.dumps(str(token or ""))
    safe_target = _json.dumps(str(target or "/"))
    safe_href = html.escape(str(short_url or "#"), quote=True)
    safe_back = html.escape(str(target or "/"), quote=True)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>Opening Verification…</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <script>
    (function(){{
      var shortUrl = {safe_short};
      var tg = window.Telegram && window.Telegram.WebApp;
      var inMiniApp = !!(tg && ((tg.initData && String(tg.initData).length > 0) || (tg.platform && tg.platform !== 'unknown')));
      if (!inMiniApp) {{
        window.location.replace(shortUrl);
      }}
    }})();
  </script>
  <style>
    body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#07090e;color:#f5f6fa;font-family:system-ui,-apple-system,sans-serif;padding:20px;text-align:center}}
    .card{{max-width:420px;width:100%;padding:28px 22px;border-radius:18px;background:#121722;border:1px solid rgba(255,255,255,.12);box-shadow:0 20px 50px rgba(0,0,0,.5)}}
    h1{{font-size:1.2rem;margin:0 0 10px}}
    p{{color:#9aa3b5;font-size:.94rem;line-height:1.5;margin:0 0 18px}}
    .btn{{display:block;width:100%;box-sizing:border-box;padding:13px 16px;border:0;border-radius:12px;font-weight:700;font-size:.96rem;cursor:pointer;text-decoration:none;margin-bottom:10px}}
    .btn-primary{{background:linear-gradient(135deg,#8b5cf6,#22d3ee);color:#fff}}
    .btn-secondary{{background:rgba(255,255,255,.08);color:#f5f6fa;border:1px solid rgba(255,255,255,.14)}}
    .status{{font-size:.84rem;color:#22d3ee;margin-top:8px;min-height:20px}}
  </style>
</head>
<body>
  <main class="card">
    <h1>🔐 Verify in Chrome</h1>
    <p>Opening the verification link in Chrome. Complete the step there, then return here to unlock automatically.</p>
    <a id="openChromeBtn" class="btn btn-primary" href="{safe_href}" target="_blank" rel="noopener">🌐 Open in Chrome</a>
    <button id="checkVerifyBtn" class="btn btn-secondary" type="button">✅ I've Verified — Continue</button>
    <a class="btn btn-secondary" href="{safe_back}">← Back</a>
    <div id="verifyStatus" class="status">Launching external browser…</div>
  </main>
  <script>
    (function(){{
      var shortUrl = {safe_short};
      var token = {safe_token};
      var target = {safe_target};
      var tg = window.Telegram && window.Telegram.WebApp;
      var statusEl = document.getElementById('verifyStatus');
      var openBtn = document.getElementById('openChromeBtn');
      var checkBtn = document.getElementById('checkVerifyBtn');

      function launchChrome() {{
        try {{
          if (tg && typeof tg.openLink === 'function') {{
            tg.openLink(shortUrl, {{ try_instant_view: false }});
            if (statusEl) statusEl.textContent = 'Opened in Chrome. Complete verification and return here.';
            return;
          }}
        }} catch (_) {{}}
        try {{
          if (/Android/i.test(navigator.userAgent || '')) {{
            var noScheme = shortUrl.replace(/^https?:\\/\\//i, '');
            var scheme = /^http:/i.test(shortUrl) ? 'http' : 'https';
            var intentUrl = 'intent://' + noScheme + '#Intent;scheme=' + scheme + ';package=com.android.chrome;S.browser_fallback_url=' + encodeURIComponent(shortUrl) + ';end';
            window.location.href = intentUrl;
            return;
          }}
        }} catch (_) {{}}
        window.open(shortUrl, '_blank', 'noopener');
      }}

      if (openBtn) {{
        openBtn.addEventListener('click', function(e){{
          e.preventDefault();
          launchChrome();
        }});
      }}

      var checking = false;
      async function checkStatus(manual) {{
        if (checking || !token) return;
        checking = true;
        try {{
          var r = await fetch('/api/shortener/status?token=' + encodeURIComponent(token), {{ cache: 'no-store', credentials: 'include' }});
          var d = r.ok ? await r.json() : null;
          if (d && d.verified) {{
            var vTok = d.token || token;
            try {{
              localStorage.setItem('_ma_sa_token', String(vTok));
              if (d.expires_at) localStorage.setItem('_ma_sa_exp', String(d.expires_at));
            }} catch (_) {{}}
            if (statusEl) statusEl.textContent = '✅ Verified! Unlocking…';
            var nextUrl = d.target || target || '/';
            try {{
              var nu = new URL(nextUrl, location.origin);
              if (!nu.searchParams.get('sa')) nu.searchParams.set('sa', vTok);
              nextUrl = nu.pathname + nu.search + nu.hash;
            }} catch (_) {{
              nextUrl = nextUrl + (nextUrl.indexOf('?') >= 0 ? '&' : '?') + 'sa=' + encodeURIComponent(vTok);
            }}
            window.location.replace(nextUrl);
            return;
          }}
          if (manual && statusEl) {{
            statusEl.textContent = '⏳ Not verified yet — finish the link in Chrome first.';
          }}
        }} catch (_) {{
          if (manual && statusEl) statusEl.textContent = 'Could not check status, try again.';
        }} finally {{
          checking = false;
        }}
      }}

      if (checkBtn) {{
        checkBtn.addEventListener('click', function(){{ checkStatus(true); }});
      }}

      try {{
        if (tg && typeof tg.ready === 'function') tg.ready();
        if (tg && typeof tg.expand === 'function') tg.expand();
      }} catch (_) {{}}

      setTimeout(launchChrome, 120);
      setInterval(function(){{ if (!document.hidden) checkStatus(false); }}, 2500);
      document.addEventListener('visibilitychange', function(){{ if (!document.hidden) checkStatus(false); }});
      window.addEventListener('focus', function(){{ checkStatus(false); }});
    }})();
  </script>
</body>
</html>"""


async def gate_request(request: Request):
    """Check verification before serving /watch* or /title/* pages.

    If shortener is enabled with at least one active provider and the visitor
    is not verified (no valid verified `site_access` cookie), generate a
    shortlink for `/get-key/{token}` and redirect directly to it.
    """
    path = request.url.path
    if not is_protected_target(path, request.url.hostname):
        return None
    if request.method not in ("GET", "HEAD"):
        return None
    cfg = await config()
    providers = [x for x in (cfg.get("shorteners") or []) if isinstance(x, dict) and x.get("url") and x.get("api_key")]
    if not cfg.get("enabled") or not providers:
        return None

    target = path + (f"?{request.url.query}" if request.url.query else "")
    now = int(time.time())
    token = (request.cookies.get("site_access") or request.query_params.get("sa") or request.headers.get("x-site-access") or "").strip()
    if token:
        rec = await db.access_keys.find_one({"token": token, "expires_at": {"$gt": now}})
        if rec and rec.get("verified", True):
            return None

    import random
    provider = random.choice(providers)
    new_token = secrets.token_urlsafe(24)
    new_key = secrets.token_urlsafe(9)
    expiry = max(1, int(cfg.get("expiry_seconds", 300)))
    origin = _request_origin(request)
    landing = f"{origin}/get-key/{new_token}"
    await db.access_keys.insert_one({
        "token": new_token,
        "key": new_key,
        "target": target,
        "scope": "site",
        "verified": False,
        "from_miniapp": (
            request.query_params.get("miniapp") == "1"
            or "tgwebapp" in str(request.url.query or "").lower()
            or "telegram" in (request.headers.get("user-agent") or "").lower()
            or "telegram" in (request.headers.get("x-requested-with") or "").lower()
        ),
        "created_at": now,
        "expires_at": now + expiry,
    })
    try:
        short_url = await create_shortlink(provider["url"], provider["api_key"], landing)
    except Exception as exc:
        safe_err = html.escape(f"{type(exc).__name__}: {exc}", quote=True)
        safe_target = html.escape(target, quote=True)
        return HTMLResponse(
            f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Verification Error</title><style>{_KEY_PAGE_STYLE}</style></head><body><main>'
            f'<h1>⚠️ Shortlink Error</h1><p class="lead">Could not generate verification shortlink.</p>'
            f'<p class="err">{safe_err}</p>'
            f'<a class="link-btn" href="{safe_target}">↻ Try Again</a></main></body></html>',
            status_code=502,
        )
    ua = (request.headers.get("user-agent") or "").lower()
    xrw = (request.headers.get("x-requested-with") or "").lower()
    is_miniapp_req = (
        request.query_params.get("miniapp") == "1"
        or "tgwebapp" in str(request.url.query or "").lower()
        or "telegram" in ua
        or "telegram" in xrw
    )
    if request.method != "HEAD" and is_miniapp_req:
        return HTMLResponse(_render_shortlink_gate_html(short_url, new_token, target), status_code=200, headers={"Cache-Control": "no-store"})
    return RedirectResponse(short_url, status_code=302, headers={"Cache-Control": "no-store"})


async def verify_key(request: Request):
    form = await request.form()
    key = str(form.get("key", "")).strip()
    target = str(form.get("target", "/"))
    if not is_protected_target(target, request.url.hostname):
        raise HTTPException(400, "Shortener verification is available only for title and watch pages")
    now = int(time.time())
    rec = await db.access_keys.find_one({"key": key, "expires_at": {"$gt": now}})
    if not rec:
        return HTMLResponse(_page_key_html(target, "Invalid or expired key. Generate a new one with Get Key."), status_code=403)
    await db.access_keys.update_one({"_id": rec["_id"]}, {"$set": {"verified": True}})
    response = RedirectResponse(target, status_code=303)
    response.set_cookie("site_access", rec["token"], max_age=max(1, rec["expires_at"] - now), httponly=True, samesite="lax", secure=_is_https_request(request))
    return response

_BLOCKED_HOSTS = {
    "www.w3.org", "w3.org", "schema.org", "example.com", "example.org",
    "localhost", "127.0.0.1",
}
_ASSET_SUFFIXES = (".svg", ".ico", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".css", ".js", ".map")


def _is_junk_short_url(candidate: str, destination: str, provider_host: str | None) -> bool:
    try:
        parsed = urllib.parse.urlsplit(candidate.strip())
    except Exception:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return True
    host = parsed.netloc.lower().split(":")[0]
    path = (parsed.path or "").lower()
    href = candidate.lower()
    if host in _BLOCKED_HOSTS or host.endswith(".w3.org"):
        return True
    if "/2000/svg" in path or path.endswith(_ASSET_SUFFIXES) or "favicon" in path:
        return True
    if "xmlns" in href or "/svg" in path:
        return True
    if "/get-key" in path:
        return True
    try:
        dest = urllib.parse.urlsplit(str(destination))
        if dest.netloc and parsed.netloc == dest.netloc and parsed.path == dest.path:
            return True
    except Exception:
        pass
    return False


def _score_short_url(candidate: str, provider_host: str | None) -> int:
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except Exception:
        return -1
    host = (parsed.netloc or "").lower().split(":")[0]
    path = parsed.path or "/"
    score = 10
    if provider_host:
        ph = provider_host.lower()
        if host == ph or host.endswith("." + ph) or ph.endswith("." + host):
            score += 50
        if "shortlink" in ph and "short" in host:
            score += 20
    if 1 < len(path) <= 40 and "." not in path:
        score += 15
    if len([p for p in path.split("/") if p]) <= 2:
        score += 5
    if parsed.scheme == "https":
        score += 3
    return score


def _usable_short_url(value, destination: str = "", provider_host: str | None = None):
    if not isinstance(value, str):
        return None
    candidate = value.strip().strip('"').strip("'")
    if not candidate:
        return None
    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        if _is_junk_short_url(candidate, destination, provider_host):
            return None
        return candidate
    return None




def _find_short_url_in_payload(payload, depth: int = 0):
    """Filestore-compatible JSON short URL extraction (shortenedUrl, short_url, …)."""
    if depth > 3 or not isinstance(payload, dict):
        return None
    if payload.get("status") == "error" or payload.get("success") is False:
        return None
    keys = (
        "shortenedUrl", "shortened_url", "short_url", "short",
        "shortlink", "shortLink", "link", "url", "output", "result",
    )
    for key in keys:
        candidate = payload.get(key)
        if isinstance(candidate, str) and candidate.strip().startswith(("http://", "https://")):
            return candidate.strip().replace("\\/", "/")
    for key in ("data", "result", "shortener", "response"):
        nested = payload.get(key)
        found = _find_short_url_in_payload(nested, depth + 1)
        if found:
            return found
    return None


def _normalize_plain_destination(destination: str) -> str:
    """Return a plain absolute http(s) URL; fully decode to avoid double-encoding for Arolinks."""
    dest = str(destination or "").strip()
    if not dest:
        raise ValueError("Destination URL is empty")
    for _ in range(3):
        try:
            decoded = urllib.parse.unquote(dest)
            if decoded == dest:
                break
            dest = decoded
        except Exception:
            break
    dest = dest.replace("\\/", "/").strip()
    if not dest.startswith(("http://", "https://")):
        dest = "https://" + dest.lstrip("/")
    parts = urllib.parse.urlsplit(dest)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"Destination URL is invalid (not a plain absolute URL): {dest[:120]}")
    return urllib.parse.urlunsplit(parts)


def _extract_provider_error(data, raw: str = "") -> str | None:
    if isinstance(data, dict):
        msg = data.get("message") or data.get("error") or data.get("detail") or data.get("msg")
        if isinstance(msg, list):
            msg = "; ".join(str(x) for x in msg if x)
        if msg:
            return str(msg)[:200]
        if data.get("status") == "error":
            return "Provider status=error (URL may be invalid or blocked)"
    if raw and len(raw) < 300 and "<" not in raw:
        return raw[:200]
    return None


async def create_shortlink(base_url: str, api_key: str, destination: str):
    """
    Filestore/Arolinks shortlink generator only.

    Sends a PLAIN absolute destination URL, encoded once in the query string.
    Arolinks error {"status":"error","message":["URL is invalid."]} means the url
    param was malformed or double-encoded — this function prevents that.
    """
    from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

    domain = str(base_url or "").strip().rstrip("/")
    key = str(api_key or "").strip()
    if not domain or not key:
        raise ValueError("Shortener domain and API key are required")
    plain_dest = _normalize_plain_destination(destination)

    if not domain.startswith(("http://", "https://")):
        domain = "https://" + domain
    domain = domain.replace("http://", "https://", 1) if domain.startswith("http://") else domain

    parsed_api = urlsplit(domain)
    if parsed_api.scheme not in ("http", "https") or not parsed_api.hostname:
        raise ValueError("Invalid shortener API endpoint")

    provider_host = parsed_api.hostname.lower()
    path = (parsed_api.path or "").rstrip("/")
    query_items = [(k, v) for k, v in parse_qsl(parsed_api.query, keep_blank_values=True) if k not in ("api", "url", "format")]

    def build(path_suffix: str, with_format: str | None = None) -> str:
        params = list(query_items)
        params.append(("api", key))
        params.append(("url", plain_dest))  # urlencode encodes once
        if with_format:
            params.append(("format", with_format))
        return urlunsplit((parsed_api.scheme, parsed_api.netloc, path_suffix or "/", urlencode(params), ""))

    endpoints: list[str] = []
    if path.endswith("/api") or path.endswith("/st"):
        endpoints.append(build(path or "/api"))
        endpoints.append(build(path or "/api", "json"))
    else:
        for suffix in ("/api", "/st", path or "/"):
            endpoints.append(build(suffix))
            endpoints.append(build(suffix, "json"))
    endpoints = list(dict.fromkeys(endpoints))[:8]
    last_error = "No valid short URL returned"

    async with httpx.AsyncClient(
        timeout=20,
        follow_redirects=False,
        headers={"Accept": "application/json, text/plain, */*", "User-Agent": "Mozilla/5.0 (compatible; HITLER YT-YT-Shortener/1.0)"},
    ) as client:
        for api_url in endpoints:
            try:
                response = await client.get(api_url)
                raw_response = (response.text or "").strip()
                data = None
                try:
                    data = response.json()
                except Exception:
                    data = None

                if isinstance(data, dict) and (
                    data.get("status") == "error"
                    or data.get("success") is False
                    or (data.get("shortenedUrl") == "" and data.get("message"))
                ):
                    last_error = _extract_provider_error(data, raw_response) or "Provider rejected the URL"
                    continue

                short_url = None
                if isinstance(data, dict):
                    short_url = _find_short_url_in_payload(data)
                if not short_url and raw_response.startswith(("http://", "https://")) and "<" not in raw_response:
                    short_url = raw_response.splitlines()[0].strip().replace("\\/", "/")

                if not short_url:
                    last_error = _extract_provider_error(data, raw_response) or f"Empty/invalid response (HTTP {response.status_code})"
                    continue

                parsed_short = urlsplit(str(short_url).strip())
                if parsed_short.scheme not in ("http", "https") or not parsed_short.hostname:
                    last_error = f"Invalid short URL host: {short_url[:80]}"
                    continue
                candidate = urlunsplit(parsed_short)
                if _is_junk_short_url(candidate, plain_dest, provider_host):
                    last_error = f"Rejected junk URL: {candidate[:80]}"
                    continue
                return candidate
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue

    raise ValueError(f"Shortener API failed: {last_error}. Destination used: {plain_dest[:120]}")



async def get_key_page(request: Request, token: str):
    now = int(time.time())
    rec = await db.access_keys.find_one({"token": token, "expires_at": {"$gt": now}})
    if not rec:
        return HTMLResponse(
            f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Expired</title><style>{_KEY_PAGE_STYLE}</style></head><body><main>'
            f'<h1>⌛ Verification expired</h1><p class="lead">Return to the page and verify again.</p></main></body></html>',
            status_code=410,
        )
    await db.access_keys.update_one({"_id": rec["_id"]}, {"$set": {"verified": True}})
    target = str(rec.get("target") or "/")
    if not is_protected_target(target):
        target = "/"
    is_https = _is_https_request(request)
    try:
        import inspect as _inspect
        _rt_call = db.site_settings.find_one({"_id": "runtime"})
        runtime = (await _rt_call) if _inspect.isawaitable(_rt_call) else {}
        if not isinstance(runtime, dict):
            runtime = {}
    except Exception:
        runtime = {}
    ma_bot = str(runtime.get("miniapp_bot_username") or "").strip().lstrip("@")
    ma_force = bool(runtime.get("miniapp_force", False))
    if ma_bot and (ma_force or rec.get("from_miniapp")):
        import base64, json as _json
        sep = "&" if "?" in target else "?"
        target_with_sa = f"{target}{sep}sa={quote(token, safe='')}"
        b64 = base64.urlsafe_b64encode(target_with_sa.encode("utf-8")).decode("ascii").rstrip("=")
        if len(b64) <= 60:
            payload = f"p_{b64}"
        elif len(token) <= 58:
            payload = f"sa_{token}"
            try:
                await db.miniapp_handoffs.insert_one({
                    "_id": token,
                    "path": target_with_sa[:512],
                    "created_at": time.time(),
                })
            except Exception:
                pass
        else:
            code = secrets.token_hex(4)
            try:
                await db.miniapp_handoffs.insert_one({
                    "_id": code,
                    "path": target_with_sa[:512],
                    "created_at": time.time(),
                })
                payload = f"h_{code}"
            except Exception:
                payload = "web"
        bot_url = f"https://t.me/{quote(ma_bot, safe='')}?start={quote(payload, safe='')}"
        tg_url = f"tg://resolve?domain={quote(ma_bot, safe='')}&start={quote(payload, safe='')}"
        safe_bot = html.escape(bot_url, quote=True)
        resp = HTMLResponse(
            f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Verified · Opening Mini App</title><style>{_KEY_PAGE_STYLE}</style></head><body><main>'
            f'<h1>✅ Verification Complete</h1><p class="lead">Redirecting you back to the Telegram Mini App…</p>'
            f'<a class="link-btn" href="{safe_bot}">🚀 Open in Mini App</a></main>'
            f'<script>(function(){{var tg={_json.dumps(tg_url)};var web={_json.dumps(bot_url)};try{{window.location.replace(tg);}}catch(_){{}}setTimeout(function(){{window.location.replace(web);}},250);}})();</script>'
            f'</body></html>',
            status_code=200,
            headers={"Cache-Control": "no-store"},
        )
        resp.set_cookie(
            "site_access",
            token,
            max_age=max(1, int(rec["expires_at"]) - now),
            httponly=True,
            samesite="none" if is_https else "lax",
            secure=is_https,
        )
        return resp
    response = RedirectResponse(target, status_code=303, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        "site_access",
        token,
        max_age=max(1, int(rec["expires_at"]) - now),
        httponly=True,
        samesite="none" if is_https else "lax",
        secure=is_https,
    )
    return response
