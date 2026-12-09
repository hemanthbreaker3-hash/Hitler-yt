# AniMovieszoneflix

High-speed Telegram media streaming, FileStore delivery, Mini App integration, and Play4u-inspired dark/amber OTT catalog website powered by **FastAPI**, **cbgram**, **MongoDB**, **Redis**, **movi-player@0.4.1**, and **Caddy / Vercel / Cloudflare Pages**.

- **Updates Channel:** https://t.me/anizoneflix

---

## Key Features

### 1. 100% Custom Built-In Player (`app/templates/watch.html`)
- **`movi-player@0.4.1` WASM Engine with Custom UI**: Powered by WebCodecs + FFmpeg WASM (`engine="wasm"`) with all native/shadow-DOM control chrome hidden and replaced by unified custom controls across mobile, tablet, and desktop.
- **Auto-Play & 100% Default Volume**: Automatically starts playback at 100% volume (`localStorage` persisted), with a one-tap unmute pill if browser autoplay policy initially mutes audio.
- **User Preferred Quality & Auto-Next Episode**: Remembers the user's selected quality (e.g. `720P`, `1080P`, `480P`) for subsequent episodes and includes a 5-second **Up Next** auto-play countdown (toggleable via `Auto-Next: ON/OFF`).
- **Custom Controls & Gestures**: Top action bar, center `-10s` / Play-Pause / `+10s` cluster, double-tap left/right seek ripples, hover/touch timestamp preview tooltip, custom volume slider (`ArrowUp`/`ArrowDown` shortcuts), custom speed popup (`0.5x`–`2.0x`), clean Audio & Subtitle track menus (stripping channel URLs from MKV metadata), Switch quality/software-decode menu, External Players (VLC, MX Player, MPV, PotPlayer, IINA, `.M3U`), and Fullscreen/Landscape bottom dock.

### 2. Catalog UI & Multi-Device Experience (`base.html`, `index.html`, `title.html`, `search.html`)
- **Play4u Dark + Amber OTT Theme**: Deep obsidian (`#0b0e14`) surfaces, `#f59e0b` amber active/season/pagination pills, `Unbounded` + `Plus Jakarta Sans` typography, collapsible left navigation rail, **Hero Spotlight**, **Top Trending**, and **Continue Watching**.
- **Responsive Zero-Cutoff Layout**: Optimized grid columns across mobile portrait, landscape, tablet, laptop, and desktop with smooth vertical scrolling and persistent `/baseurl` routing.

### 3. Multi-Bot System (`app/bot/main.py`, `app/bot/autoupdate.py`, `app/utils/button_build.py`)
- **Main Bot & Search-Enabled Admin Commands**: Supports search & paginated pickers across `/ubdate`, `/addgroups`, `/languages`, `/categories`, `/edit`, `/manage`, and `/changeposter`, plus `/help` and `/ping`.
- **Dedicated FileStore Bot (`/filestore`)**: Interactive Season → Episode → Quality navigator, bulk season delivery, colored inline buttons, and MongoDB-backed auto-delete queue (`/fspanel`, `/autodel`).
- **Dedicated Mini App Bot (`/miniapp`)**: Deep-link handoff (`p_<b64>` / `h_<code>` shortener) and Force Subscribe verification.
- **Auto-Update Broadcaster (`/autoubdate`)**: Deduplicated channel posting, Portrait/Landscape poster toggles, automatic first/majority-group audio language detection, and colored **GET FILES** + **STREAM & DOWNLOAD** buttons.

---

## Bot Admin Commands

| Command | Description |
| --- | --- |
| `/start` | Start bot or open `file_` / `grp_` FileStore deep links |
| `/help` / `/ping` | Show command reference or check bot latency |
| `/search <query>` | Search TMDB and publish catalog pages (`movie:` / `tv:`) |
| `/batch <range> [filter] [-new]` | Cached batch link generator (`.txt` export if >3 messages) |
| `/link` / `/genlink` | Generate watch, download, or FileStore deep links |
| `/addgroups <name/slug/url>` + `/done` | Search catalog pages and publish Watch/Download groups |
| `/ubdate <query>` | Search/list catalog pages alphabetically with pagination |
| `/autoubdate` | Manage auto-update channels & Portrait/Landscape posters |
| `/button` | Build and preview channel posts with colored URL buttons |
| `/miniapp` | Configure dedicated Website Mini App bot & Force Subscribe |
| `/filestore <token>` | Configure dedicated FileStore bot |
| `/fspanel` / `/autodel` | Manage FileStore admins, FSub channels, and auto-delete timer |
| `/languages` / `/categories` | Search pages and update audio languages or categories |
| `/changeposter` | Search pages and replace Home Grid or Page poster image |
| `/addbots` | Pool helper bot tokens for parallel streaming & downloads |
| `/shorteners` | Configure link shorteners & verification expiry |
| `/baseurl <url\|off>` | Set permanent public Base URL for all bots & Watch/Download links |
| `/backendurl <url>` | Set backend tunnel/server URL |
| `/duckdns` / `/dynu` / `/dynv6` | Configure Dynamic DNS & HTTPS |
| `/panel` / `/manage` / `/edit` | Open web admin panel or search & edit pages |
| `/save` | Export/restore full MongoDB backup ZIP |
| `/ss` / `/sv` / `/mi` | Generate screenshots, sample video, or MediaInfo |

---

## Deployment

### 1. VPS One-Click Deploy (`deploy.vps` & `deploy-user.vps`)
```bash
bash deploy.vps
```
- Supports `ACCESS=auto` (default), `ACCESS=sudo`, or `ACCESS=nonroot` (`deploy-user.vps` without `sudo`).
- Supports `export dns=duckdns`, `export dns=dynu`, `export dns=dynv6`, or Cloudflare Quick Tunnel.
- Automatically restarts the main bot, FileStore bot, Mini App bot, and helper bot pool from MongoDB on boot.

### 2. Docker Compose
```bash
docker compose up -d --build
```

### 3. Vercel / Cloudflare Pages Gateway
Deploy `api/[...path].js` (Vercel) or `functions/[[path]].js` (Cloudflare Pages) with `MONGODB_URI` and `DB_NAME` configured to share the catalog and stream via your VPS backend URL.
