# HITLER YT

High-speed Telegram media streaming, FileStore delivery, Mini App integration, and Netflix-style Red + Blue catalog website powered by **FastAPI**, **cbgram**, **MongoDB**, **Redis**, **movi-player@0.4.1**, and **Caddy / Vercel / Cloudflare Pages**.

- **Updates Channel:** https://t.me/HiTLERYT

---

## Key Features

### 1. Streaming & Built-In Player (`app/templates/watch.html`, `api/[...path].js`)
- **Strict `movi-player@0.4.1` (`engine="wasm"`)**: Uses WebCodecs + FFmpeg WASM directly in the browser with automatic Shadow DOM `"Try Software Decoding"` and `sw` attribute escalation for HEVC, MKV, AV1, and multi-audio files—with all UI branded to **HITLER YT**.
- **Zero-Prefetch Multi-Bot Streaming (`app/streamer/engine.py`)**: Streams directly from least-loaded `/addbots` helper bots (`MAX_CONCURRENT_PER_CLIENT = 128`) with instant `2.0s` probe failover, RFC 7233 `206 Partial Content` + `ETag` support, and multi-connection download acceleration.
- **Watch Page Controls**: **Switch** (qualities & `⚡ Force Software Decode`), **External Players** (VLC, MX Player, MPV, PotPlayer, IINA, `.M3U`), **📦 Get Full Season / Extra / All** (with quality switch picker `480p` / `720p` / `1080p`), and responsive **Episodes / Seasons / EXTRA** sidebar.

### 2. Catalog UI & Mobile Experience (`base.html`, `index.html`, `title.html`, `search.html`)
- **Red + Blue Cinema UI**: Adaptive portrait (`2:3`) & landscape (`16:9`) masonry catalog grid (`2` cols mobile, `3` tablet, `4` laptop, `5` desktop), `16:9` **Hero Spotlight** & **Top Trending**, **Continue Watching** deduplicated by series, and swipeable mobile navigation/category strips.
- **Consistent Base URL**: All bots and FileStore deliveries prioritize the admin-configured `/baseurl` (or active website/tunnel URL) for both Watch and Download links.

### 3. Multi-Bot System (`app/bot/main.py`, `app/utils/button_build.py`)
- **Native Telegram Bot API Colored Buttons (`app/utils/button_build.py`)**: Routes inline keyboards through Telegram Bot API (`primary` blue, `success` green, `danger` red) across the main bot, FileStore bot, and Mini App bot, with **⬅️ Back** navigation across menus.
- **Dedicated FileStore Bot (`/filestore`)**:
  - Attaches colored **Watch Online**, **Direct Download**, and **Updates Channel** buttons directly onto delivered content (no separate info message).
  - Interactive **Season → Episode (5/row, paginated) → Switch/Quality → Send Content** navigator (`📦 GET FILES` / `📦 Get Full Season`), plus **⚡ All 480p / 720p / 1080p** bulk season delivery.
  - Persistent MongoDB-backed auto-delete sweeper (`db.autodelete_queue`) that survives restarts/redeploys, configurable via `/fspanel` or `/autodel`.
- **Dedicated Mini App Bot (`/miniapp`)**:
  - Exact-page deep-link handoff (`p_<b64>` / `/api/miniapp/handoff`), **🔒 Force Mini App**, and silent background `/api/miniapp/check-fsub` redirecting unjoined users to the bot with Join buttons before reopening the exact page.
- **Channel Post Builder (`/button`)**:
  - Set **Post Channel** (with admin/post permission verification), toggle **Font Bold**, reply to any photo/video/document/text with `/button` using `B1{blue}: Name : URL -r1` / `-r2`, preview with live colored buttons, and publish to the channel.
- **Auto-Update Broadcaster (`/autoubdate`)**:
  - Per-type **Portrait / Landscape** image toggles, **📦 𝗚𝗘𝗧 𝗙𝗜𝗟𝗘𝗦** (all available seasons/episodes/extra in FileStore bot) in Row 1, and **🎬 / 🚀 𝗦𝗧𝗥𝗘𝗔𝗠 & 𝗗𝗢𝗪𝗡𝗟𝗢𝗔𝗗** in Row 2.

---

## Bot Admin Commands

| Command | Description |
| --- | --- |
| `/start` | Start bot or open `file_` / `grp_` FileStore deep links |
| `/search <query>` | Search TMDB and publish catalog pages (`movie:` / `tv:`) |
| `/batch <range> [filter] [-new]` | Cached batch link generator (`.txt` export if >3 messages) |
| `/link` | Generate watch & download links for media |
| `/genlink` | Reply to any file/media/message for a FileStore deep link |
| `/addgroups <name/slug/url>` + `/done` | Search existing website pages by name or slug and publish Watch/Download groups |
| `/autoubdate` | Manage auto-update channels & Portrait/Landscape posters |
| `/button` | Build and preview channel posts with colored URL buttons |
| `/miniapp` | Configure dedicated Website Mini App bot & Force Subscribe |
| `/filestore <token>` | Configure dedicated FileStore bot |
| `/fspanel` | Manage FileStore admins, FSub channels, and auto-delete |
| `/autodel <duration\|off>` | Set FileStore auto-delete timer (`30s`, `5m`, `1h`, `off`) |
| `/languages` | Set audio languages on catalog pages |
| `/changeposter` | Replace Home Grid or Page poster image |
| `/addbots` | Pool helper bot tokens for parallel streaming & downloads |
| `/shorteners` | Configure link shorteners & verification expiry |
| `/baseurl <url\|off>` | Override public Base URL for Watch & Download links |
| `/backendurl <url>` | Set backend tunnel/server URL |
| `/duckdns` / `/dynu` / `/dynv6` | Configure Dynamic DNS & HTTPS |
| `/panel` / `/manage` / `/edit` | Open web admin panel or page editor |
| `/save` | Export/restore full MongoDB backup ZIP |
| `/ss` / `/sv` / `/mi` | Generate screenshots, sample video, or MediaInfo |

---

## Deployment

### 1. VPS One-Click Deploy (`deploy.vps` & `deploy-user.vps`)
```bash
bash deploy.vps
```
- Supports `ACCESS=auto` (default), `ACCESS=sudo`, or `ACCESS=nonroot` (runs `deploy-user.vps` without `sudo` using `$HOME/.local/bin` and `PORT=8000`).
- Supports `export dns=duckdns`, `export dns=dynu`, `export dns=dyn6`, or Cloudflare Quick Tunnel.
- On redeploy/restart, `app/main.py` automatically restarts the main bot, FileStore bot, Mini App bot, and helper bot pool from MongoDB.

### 2. Docker Compose
```bash
docker compose up -d --build
```

### 3. Vercel / Cloudflare Pages Gateway
Deploy `api/[...path].js` (Vercel) or `functions/[[path]].js` (Cloudflare Pages) with `MONGODB_URI` and `DB_NAME` configured to share the catalog and stream via your VPS backend URL.
