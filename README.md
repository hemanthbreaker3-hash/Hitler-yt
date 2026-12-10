# HITLER YT — Anime, Movies & Streaming Platform + Telegram Bot

A full-stack **Anime, Movies & Web Series** streaming platform and **Telegram Bot** powered by **FastAPI**, **MongoDB**, **cbgram (Pyrogram)**, and **Movi Player** (WASM + WebCodecs). Designed for high-speed parallel Telegram streaming, universal download-to-watch compatibility, and serverless frontend hosting on **Vercel** or **Cloudflare Pages**.

---

## Features

- **Modern Responsive OTT UI**: Clean dark-mode interface built with an **Orange, Green, Red, Blue, White, and Black** palette, fully responsive across mobile (`2–3` columns), tablet (`4` columns), laptop (`5` columns), desktop (`6` columns), and ultra-wide (`7` columns) screens.
- **Strict Movi Player Integration**: Hardware/WASM playback via `<movi-player>` with custom Shadow-DOM-safe controls (`-10s`/`+10s`, `0.5x–2.0x` speed, audio track switching, subtitle selection, aspect-ratio fit, Picture-in-Picture, landscape fullscreen lock, and automatic stall/buffering recovery).
- **Universal Download-to-Watch Compatibility**: Every `/dl/<code>`, `/stream/<code>`, `/remux/<code>`, `t.me/...?start=file_<code>`, and direct external media URL plays seamlessly through **Watch Now** (`/watch/<code>`, `/watch?path=<code>`, `/watch?url=...`).
- **Multi-Bot Parallel Streaming Engine**: Pool multiple Telegram bot tokens (`/addbots`) for high-throughput parallel chunk prefetching with RFC 7233 Byte-Range (`206 Partial Content`) support.
- **Dedicated FileStore & Mini App Bots**: Separate FileStore bot (`/filestore`) for `file_<code>` deep links and Mini App bot (`/miniapp`) with silent background Force-Subscribe verification.
- **Dynamic DNS & Tunneling**: Built-in support for **Cloudflare Quick Tunnel**, **DuckDNS** (`/duckdns`), **Dynu** (`/dynu*`), and **Dynv6** (`/dynv6`), plus instant `/baseurl` rewriting across all catalog pages.
- **Serverless Frontend Support**: Deploy the catalog, search, title, and watch frontend to **Vercel** (`api/[...path].js`) or **Cloudflare Pages** (`functions/[[path]].js`) backed directly by MongoDB and TMDB.

---

## Project Structure

```text
├── api/                  # Vercel serverless API & SSR frontend (index.js, [...path].js)
├── app/
│   ├── admin/            # Admin authentication & dashboard routes
│   ├── bot/              # Telegram bot commands, callbacks, FSub, batch, autoupdate
│   ├── cache/            # Redis / memory caching helpers
│   ├── database/         # MongoDB Motor connection, settings & indexes
│   ├── models/           # Pydantic schemas
│   ├── static/           # Static assets & fallback poster images
│   ├── streamer/         # Parallel Telegram chunk streamer, ffmpeg remux & ffprobe
│   ├── templates/        # Jinja2 HTML templates (base, index, search, title, watch, admin)
│   ├── utils/            # Helpers, FSub, DDNS (DuckDNS/Dynu/Dynv6), autoupdate, rate limiter
│   ├── cms.py            # Catalog API, TMDB backdrop sync, Mini App & M3U endpoints
│   ├── main.py           # FastAPI application entrypoint
│   └── shorteners.py     # Optional URL shortener gate
├── functions/            # Cloudflare Pages Edge handler
├── tests/                # Automated unit & integration tests
├── config.py             # Environment configuration loader
├── deploy.vps            # Automated VPS deployment script with Caddy HTTPS
├── Dockerfile            # Container build with Python + FFmpeg
├── docker-compose.yml    # Docker Compose stack
├── requirements.txt      # Python dependencies
└── vercel.json           # Vercel routing configuration
```

---

## Environment Configuration

Copy `.env.example` to `.env` and configure the required variables:

| Variable | Required | Description |
| :--- | :---: | :--- |
| `API_ID` | Yes | Telegram API ID from [my.telegram.org](https://my.telegram.org) |
| `API_HASH` | Yes | Telegram API Hash from [my.telegram.org](https://my.telegram.org) |
| `BOT_TOKEN` | Yes | Main Telegram Bot token from [@BotFather](https://t.me/BotFather) |
| `OWNER_ID` | Yes | Numeric Telegram user ID of the bot owner |
| `MONGODB_URI` | Yes | MongoDB connection string |
| `DATABASE_NAME` | Yes | MongoDB database name (e.g. `hitler_yt_db`) |
| `TMDB_API_KEY` | Yes | TMDB API v3 key for posters, backdrops & metadata |
| `BASE_URL` | No | Public HTTPS URL of your VPS/tunnel (can be set via `/baseurl`) |
| `PORT` | No | Web server port (default: `8000`) |
| `ADMIN_USERNAME` | No | Web admin panel username (can be updated via `/username`) |
| `ADMIN_PASSWORD` | No | Web admin panel password (can be updated via `/password`) |
| `UPDATE_CHANNEL_URL` | No | Telegram updates channel URL shown in header/footer/popup |

---

## Installation & Running Locally

### 1. Prerequisites
- Python **3.11+**
- **FFmpeg** & **FFprobe** installed in system `PATH`
- **MongoDB** (Atlas or local)

### 2. Setup
```bash
git clone <your-repo-url>
cd Hitler-yt-main
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your credentials
```

### 3. Run the Server & Bot
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Visit `http://localhost:8000` for the web catalog and `http://localhost:8000/panel` for the admin panel.

---

## Deployment

### Option A: Automated VPS Deployment (`deploy.vps`)
Supports Ubuntu/Debian VPS with automatic **Caddy** HTTPS reverse proxy and optional DDNS (`duckdns`, `dyno`, or `dyn6`):
```bash
chmod +x deploy.vps
export dns=duckdns   # or dyno / dyn6
./deploy.vps
```

### Option B: Docker / Docker Compose
```bash
docker compose up -d --build
```

### Option C: Vercel (Frontend + Catalog SSR)
1. Import the repository into Vercel.
2. Set `MONGODB_URI`, `DATABASE_NAME`, and `TMDB_API_KEY` in Vercel Environment Variables.
3. Deploy — `api/[...path].js` serves the catalog, search, title, and watch pages directly from MongoDB while streaming media from your VPS/tunnel.

### Option D: Cloudflare Pages
1. Connect the repository to Cloudflare Pages (build output: `public`, functions: `functions/[[path]].js`).
2. Add `MONGODB_URI`, `DATABASE_NAME`, and `TMDB_API_KEY` in Pages Environment Variables.

---

## Telegram Bot Commands

### User Commands
- `/start` — Start the bot or open a deep-linked file / Mini App
- `/help` — Show available commands and usage
- `/search <query>` — Search the media catalog
- `/ping` — Check bot & database latency
- `/about` — Service information

### Admin & Catalog Commands
- `/panel` — Open web admin panel credentials & link
- `/stats` — View users, files, and system stats
- `/link` / `/genlink` — Generate Watch & Download links for a forwarded/replied file
- `/batch` — Batch-process multiple channel/group messages into Watch & Download links (supports `-new` and `.txt` export)
- `/addgroups <title>` & `/done` — Attach Watch/Download groups to an existing catalog page
- `/autoubdate` — Format and post movie/series update cards with TMDB info
- `/languages <page_link>` — Set comma-separated languages for a catalog page
- `/changeposter <query>` — Update custom poster/thumbnail for a catalog page
- `/categories`, `/edit`, `/manage` — Manage catalog categories and pages
- `/addbots` — Add helper bot tokens to boost parallel streaming/download speed
- `/filestore <token>` & `/fspanel` — Configure dedicated FileStore bot & Force-Sub
- `/miniapp` — Configure Telegram Mini App bot & Force-Sub
- `/baseurl <url|off>` — Set or clear the active public base URL across all links
- `/duckdns`, `/dynu`, `/dynv6` — Configure dynamic DNS providers
- `/shorteners` — Manage URL shortener gates
- `/broadcast`, `/ban`, `/unban`, `/autodel`, `/del`, `/save` — User management & database backup/restore

---

## Testing

Run the test suite:
```bash
python3 -m unittest discover -s tests -v
```
