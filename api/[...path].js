import crypto from 'node:crypto';
import http from 'node:http';
import https from 'node:https';
import { MongoClient } from 'mongodb';

// Disable request parsing so range requests and streamed media bodies pass through untouched.
// Disable the platform response-size warning for streamed video responses.
export const config = { api: { bodyParser: false, responseLimit: false }, maxDuration: 300 };

const API_SUBPATHS = new Set([
  'catalog',
  'categories',
  'site-settings',
  'public',
  'health',
  'admin',
  'tracks',
  'views', // Playback view registration endpoint on the Python backend.
  'miniapp',
  'filestore',
  'updates',
  'tmdb-backdrop',
  'm3u',
]);

const _proxyHttpAgent = new http.Agent({ keepAlive: true, keepAliveMsecs: 30000, maxSockets: 256, maxFreeSockets: 64, scheduling: 'lifo' });
const _proxyHttpsAgent = new https.Agent({ keepAlive: true, keepAliveMsecs: 30000, maxSockets: 256, maxFreeSockets: 64, scheduling: 'lifo' });
const _proxyHealthMap = new Map();
function _sortProxyPoolByHealth(urls) {
  const now = Date.now();
  return urls.slice().sort((a, b) => {
    const ha = _proxyHealthMap.get(a) || { ewma: 250, downUntil: 0 };
    const hb = _proxyHealthMap.get(b) || { ewma: 250, downUntil: 0 };
    const aDown = ha.downUntil > now ? 1 : 0;
    const bDown = hb.downUntil > now ? 1 : 0;
    if (aDown !== bDown) return aDown - bDown;
    return ha.ewma - hb.ewma;
  });
}
function _recordProxyHealth(base, ms, failed) {
  const cur = _proxyHealthMap.get(base) || { ewma: 250, downUntil: 0 };
  if (failed) {
    cur.ewma = Math.min(cur.ewma * 2, 15000);
    cur.downUntil = Date.now() + 30000;
  } else {
    cur.ewma = 0.65 * cur.ewma + 0.35 * Math.max(5, ms);
    cur.downUntil = 0;
  }
  _proxyHealthMap.set(base, cur);
}

let mongoClientPromise = null;
let resolvedDbName = null;

function getMongoUri() {
  return String(
    process.env.MONGODB_URI ||
    process.env.MONGO_URL ||
    process.env.MONGO_URI ||
    process.env.DATABASE_URL ||
    process.env.DATABASE_URI ||
    ''
  ).trim();
}

function extractDbNameFromUri(uri) {
  try {
    const parsed = new URL(uri);
    const name = (parsed.pathname || '').replace(/^\/+/, '').split('/')[0].trim();
    if (name && name !== 'admin') return decodeURIComponent(name);
  } catch {}
  return '';
}

async function getMongoClient() {
  const uri = getMongoUri();
  if (!uri) throw new Error('MONGODB_URI is not configured');
  if (process.env.CF_PAGES === '1') {
    const client = new MongoClient(uri, {
      serverSelectionTimeoutMS: 8000,
      connectTimeoutMS: 8000,
      maxPoolSize: 4,
    });
    return client.connect();
  }
  if (!mongoClientPromise) {
    const client = new MongoClient(uri, {
      serverSelectionTimeoutMS: 8000,
      connectTimeoutMS: 8000,
      maxPoolSize: 25, minPoolSize: 2, maxIdleTimeMS: 30000,
    });
    mongoClientPromise = client.connect().catch((error) => {
      mongoClientPromise = null;
      throw error;
    });
  }
  return mongoClientPromise;
}

function dbCandidateNames() {
  const envName = String(process.env.DATABASE_NAME || process.env.MONGODB_DB_NAME || process.env.DB_NAME || process.env.MONGO_DB_NAME || '').trim();
  const uriName = extractDbNameFromUri(getMongoUri());
  return [...new Set([envName, uriName, 'tg_media_bot', 'file2link'].filter(Boolean))];
}

async function getDatabase() {
  const client = await getMongoClient();
  if (resolvedDbName) return client.db(resolvedDbName);

  const candidates = dbCandidateNames();
  const primary = candidates[0] || 'tg_media_bot';

  try {
    // Prefer a DB that already has shortener_config or catalog data from the bot.
    let best = null;
    let bestScore = -1;
    for (const candidate of candidates) {
      const db = client.db(candidate);
      const [pages, settings, files, users, shortener] = await Promise.all([
        db.collection('catalog_pages').estimatedDocumentCount().catch(() => 0),
        db.collection('site_settings').estimatedDocumentCount().catch(() => 0),
        db.collection('files').estimatedDocumentCount().catch(() => 0),
        db.collection('users').estimatedDocumentCount().catch(() => 0),
        db.collection('site_settings').findOne({ _id: 'shortener_config' }).catch(() => null),
      ]);
      const score =
        (pages > 0 ? 8 : 0) +
        (settings > 0 ? 4 : 0) +
        (files > 0 ? 2 : 0) +
        (users > 0 ? 1 : 0) +
        (shortener && shortener.enabled ? 16 : shortener ? 6 : 0);
      if (score > bestScore) {
        bestScore = score;
        best = candidate;
      }
    }
    if (best && bestScore > 0) {
      resolvedDbName = best;
      return client.db(best);
    }
  } catch {}

  resolvedDbName = primary;
  return client.db(primary);
}

function isShortenerEnabled(cfg) {
  if (!cfg || typeof cfg !== 'object') return false;
  const v = cfg.enabled;
  return v === true || v === 1 || v === '1' || String(v).toLowerCase() === 'true';
}

/** Load shortener_config from the active DB, then fall back across candidate DBs. */
async function loadShortenerConfig(db) {
  try {
    const local = await db.collection('site_settings').findOne({ _id: 'shortener_config' });
    if (local) return local;
    const client = await getMongoClient();
    for (const name of dbCandidateNames()) {
      try {
        if (resolvedDbName && name === resolvedDbName) continue;
        const alt = await client.db(name).collection('site_settings').findOne({ _id: 'shortener_config' });
        if (alt) return alt;
      } catch {}
    }
    return { enabled: false, shorteners: [], expiry_seconds: 300 };
  } catch {
    return { enabled: false, shorteners: [], expiry_seconds: 300 };
  }
}

function sendJson(res, status, payload) {
  res.statusCode = status;
  res.setHeader('Content-Type', 'application/json; charset=utf-8');
  res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0');
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.end(JSON.stringify(payload));
}

function sendHtml(res, status, html, cacheControl = 'no-store, no-cache, must-revalidate, max-age=0') {
  res.statusCode = status;
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  res.setHeader('Cache-Control', cacheControl);
  res.end(html);
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}

function safeJsonForScript(value) {
  return JSON.stringify(value ?? null)
    .replace(/</g, '\\u003c')
    .replace(/>/g, '\\u003e')
    .replace(/&/g, '\\u0026');
}

function validPublicUrl(value) {
  if (!value || typeof value !== 'string') return null;
  let trimmed = value.trim().replace(/\/+$/, '');
  if (!trimmed) return null;
  if (!/^https?:\/\//i.test(trimmed)) trimmed = 'https://' + trimmed;
  try {
    const url = new URL(trimmed);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) return null;
    const host = (url.hostname || '').toLowerCase().replace(/\.$/, '');
    if (!host || ['localhost', '127.0.0.1', '0.0.0.0'].includes(host)) return null;
    if (host.endsWith('.local') || host.endsWith('.internal') || !host.includes('.')) return null;
    return url.origin + url.pathname.replace(/\/+$/, '');
  } catch {
    return null;
  }
}

function isTryCloudflareUrl(value) {
  const valid = validPublicUrl(value);
  if (!valid) return false;
  try {
    const host = new URL(valid).hostname.toLowerCase();
    return host === 'ngrok-free.app' || host.endsWith('.ngrok-free.app') ||
    host === 'ngrok-free.dev' || host.endsWith('.ngrok-free.dev') ||
    host === 'ngrok.io' || host.endsWith('.ngrok.io') ||
    host === 'trycloudflare.com' || host.endsWith('.trycloudflare.com');
  } catch {
    return false;
  }
}

function isVercelUrl(value) {
  const valid = validPublicUrl(value);
  if (!valid) return false;
  try {
    const host = new URL(valid).hostname.toLowerCase();
    return host === 'vercel.app' || host.endsWith('.vercel.app');
  } catch {
    return false;
  }
}

function rewriteMediaOrButtonUrl(targetUrl, cloudflareBase, forceReplaceDomain = true) {
  const target = String(targetUrl || '').trim();
  const cfValid = validPublicUrl(cloudflareBase);
  if (!target || !cfValid) return target;

  if (target.startsWith('/')) {
    return cfValid + target;
  }

  try {
    const parsed = new URL(target);
    if (!['http:', 'https:'].includes(parsed.protocol)) return target;
    const cf = new URL(cfValid);
    const host = parsed.hostname.toLowerCase();
    if (host === 't.me' || host === 'telegram.me' || host === 'telegram.dog' || host.endsWith('.t.me')) {
      return target;
    }
    const isMediaPath = /^\/(dl|stream|watch|remux)\//.test(parsed.pathname);
    if (forceReplaceDomain || isMediaPath || host.endsWith('.trycloudflare.com') || host.endsWith('.ngrok-free.app') || host.endsWith('.ngrok-free.dev') || host.endsWith('.ngrok.io') || host.endsWith('.vercel.app')) {
      parsed.protocol = cf.protocol;
      parsed.host = cf.host;
      return parsed.toString();
    }
  } catch {}
  return target;
}

function normalizeAndRewritePageGroups(groups, cloudflareBase) {
  if (!Array.isArray(groups)) return [];
  let watchIdx = 0;
  let dlIdx = 0;
  const out = [];
  for (const group of groups) {
    if (!group || typeof group !== 'object') continue;
    const box = String(group.box || 'watch').trim().toLowerCase() === 'download' ? 'download' : 'watch';
    const defaultGName = box === 'watch' ? `Watch Group ${++watchIdx}` : `Download Group ${++dlIdx}`;
    const name = String(group.name || '').trim() || defaultGName;
    const rawButtons = Array.isArray(group.buttons) ? group.buttons : [];
    const buttons = [];
    for (let i = 0; i < rawButtons.length; i++) {
      const btn = rawButtons[i];
      if (!btn || typeof btn !== 'object') continue;
      let bName = String(btn.name || '').trim();
      let bUrl = String(btn.url || '').trim();
      if (!bName && !bUrl) continue;
      if (!bName) bName = `${box === 'watch' ? 'Watch' : 'Download'} ${i + 1}`;
      if (bUrl && !/^(https?:\/\/|\/)/i.test(bUrl)) bUrl = 'https://' + bUrl;
      if (bUrl) {
        buttons.push({
          name: bName,
          url: rewriteMediaOrButtonUrl(bUrl, cloudflareBase, true),
        });
      }
    }
    out.push({ box, name, buttons });
  }
  return out;
}

function serializeCatalogDoc(doc, cloudflareBase) {
  if (!doc || typeof doc !== 'object') return {};
  const copy = {};
  for (const [k, v] of Object.entries(doc)) {
    if (k === '_id') continue;
    if (v instanceof Date) copy[k] = v.toISOString();
    else if (typeof v === 'number' && !Number.isFinite(v)) copy[k] = null;
    else copy[k] = v;
  }
  copy.groups = normalizeAndRewritePageGroups(copy.groups || [], cloudflareBase);
  let wbLabel = '';
  for (const g of copy.groups) {
    if (!g || typeof g !== 'object') continue;
    const box = String(g.box || 'watch').trim().toLowerCase();
    if (box && box !== 'watch') continue;
    const btns = (Array.isArray(g.buttons) ? g.buttons : [])
      .map(b => String((b && (b.name || b.text)) || '').trim())
      .filter(Boolean);
    if (btns.length) {
      wbLabel = btns.join(' . ');
      break;
    }
  }
  copy.watch_buttons_label = wbLabel;
  return copy;
}

async function rewriteAllStoredCatalogButtons(db, cloudflareBase) {
  const cfValid = validPublicUrl(cloudflareBase);
  if (!cfValid) return 0;
  let updated = 0;
  try {
    const pages = db.collection('catalog_pages');
    const docs = await pages.find({ 'groups.0': { $exists: true } }, { projection: { _id: 1, groups: 1 } }).toArray();
    for (const doc of docs) {
      const oldGroups = Array.isArray(doc.groups) ? doc.groups : [];
      const newGroups = normalizeAndRewritePageGroups(oldGroups, cfValid);
      if (JSON.stringify(oldGroups) !== JSON.stringify(newGroups)) {
        await pages.updateOne(
          { _id: doc._id },
          { $set: { groups: newGroups, updated_at: new Date() } },
        );
        updated += 1;
      }
    }
  } catch (err) {
    console.warn('Could not rewrite stored catalog buttons:', err?.message || err);
  }
  return updated;
}

async function getSettingsState(db, req = null) {
  const runtime = (await db.collection('site_settings').findOne({ _id: 'runtime' }).catch(() => null)) || {};
  const rows = await db
    .collection('settings')
    .find(
      { key: { $in: ['admin_base_url', 'base_url', 'backend_url', 'ngrok_url', 'cloudflare_url', 'vercel_url', 'website_urls', 'tmdb_api_key', 'admin_panel_token', 'panel_username', 'panel_password_salt', 'panel_password_hash'] } },
      { projection: { key: 1, value: 1 } },
    )
    .toArray()
    .catch(() => []);

  const map = Object.fromEntries(rows.map((r) => [r.key, r.value]));
  const rawWebsiteUrls = Array.isArray(map.website_urls)
    ? map.website_urls.map(String)
    : map.website_urls
    ? [String(map.website_urls)]
    : [];
  const websiteUrls = rawWebsiteUrls.filter((u) => !isTryCloudflareUrl(u));

  const isTunnelHost = (u) => {
    const low = String(u || '').toLowerCase();
    return low.includes('trycloudflare.com') || low.includes('ngrok-free.app') || low.includes('ngrok-free.dev') || low.includes('ngrok.io');
  };
  const adminBaseUrl = validPublicUrl(map.admin_base_url) || '';
  const cfCandidates = [
    adminBaseUrl,
    map.base_url,
    process.env.BASE_URL,
    map.backend_url,
    process.env.BACKEND_URL,
    map.ngrok_url,
    process.env.NGROK_URL,
    map.cloudflare_url,
    process.env.CLOUDFLARE_URL,
  ]
    .map(validPublicUrl)
    .filter(Boolean);

  const cloudflareUrl =
    adminBaseUrl ||
    cfCandidates.find((u) => !isTunnelHost(u) && !isVercelUrl(u)) ||
    cfCandidates.find((u) => !isTunnelHost(u)) ||
    cfCandidates.find((u) => !isVercelUrl(u)) ||
    cfCandidates[0] ||
    '';

  const hostUrl =
    req && req.headers?.host
      ? validPublicUrl(`https://${String(req.headers.host).split(',')[0].trim()}`)
      : null;

  const vercelUrl =
    validPublicUrl(map.vercel_url) ||
    validPublicUrl(process.env.WEBSITE_URL) ||
    (process.env.VERCEL_PROJECT_PRODUCTION_URL
      ? validPublicUrl(`https://${process.env.VERCEL_PROJECT_PRODUCTION_URL}`)
      : null) ||
    (hostUrl && !isTryCloudflareUrl(hostUrl) ? hostUrl : null) ||
    '';

  const fsUser = String(runtime.filestore_bot_username || '').trim().replace(/^@+/, '');
  return {
    downloads_enabled: runtime.downloads_enabled !== false,
    streaming_enabled: runtime.streaming_enabled !== false,
    built_in_player_enabled: runtime.built_in_player_enabled !== false,
    auto_player_redirect: runtime.auto_player_redirect === true,
    access_mode: runtime.access_mode || 'all',
    filestore_bot_username: fsUser,
    miniapp_force: runtime.miniapp_force === true,
    miniapp_fsub_enabled: Boolean((Array.isArray(runtime.miniapp_fsub) && runtime.miniapp_fsub.length) || (Array.isArray(runtime.runtime_fsub) && runtime.runtime_fsub.length)),
    miniapp_bot_username: String(runtime.miniapp_bot_username || '').trim().replace(/^@+/, ''),
    update_channel_url: String(map.update_channel_url || process.env.UPDATE_CHANNEL_URL || '').trim(),
    base_url: adminBaseUrl || cloudflareUrl || validPublicUrl(map.base_url) || vercelUrl || '',
    backend_url: adminBaseUrl || cloudflareUrl || validPublicUrl(map.backend_url) || '',
    ngrok_url: cloudflareUrl,
    cloudflare_url: cloudflareUrl,
    vercel_url: vercelUrl,
    website_urls: websiteUrls,
    _raw_map: map,
  };
}

async function syncVercelWebsiteUrls(req, db) {
  try {
    const candidates = [
      req.headers.host ? `https://${String(req.headers.host).split(',')[0].trim()}` : '',
      process.env.VERCEL_PROJECT_PRODUCTION_URL ? `https://${process.env.VERCEL_PROJECT_PRODUCTION_URL}` : '',
      process.env.VERCEL_URL ? `https://${process.env.VERCEL_URL}` : '',
      process.env.WEBSITE_URL || '',
    ];
    const urls = [...new Set(candidates.map(validPublicUrl).filter((u) => u && !isTryCloudflareUrl(u)))];
    const settings = db.collection('settings');
    const existing = await settings.findOne({ key: 'website_urls' }, { projection: { value: 1 } });
    const currentList = Array.isArray(existing?.value)
      ? existing.value.map(String).filter((u) => !isTryCloudflareUrl(u))
      : [];
    const merged = [...new Set([...currentList, ...urls])];
    if (merged.length) {
      await settings
        .updateOne({ key: 'website_urls' }, { $set: { value: merged, updated_at: new Date() } }, { upsert: true })
        .catch(() => {});
    }
    const productionCandidate =
      process.env.WEBSITE_URL ||
      (process.env.VERCEL_PROJECT_PRODUCTION_URL
        ? `https://${process.env.VERCEL_PROJECT_PRODUCTION_URL}`
        : req.headers.host
        ? `https://${String(req.headers.host).split(',')[0].trim()}`
        : '');
    const production = validPublicUrl(productionCandidate);
    if (production && !isTryCloudflareUrl(production)) {
      await settings
        .updateOne({ key: 'vercel_url' }, { $set: { value: production, updated_at: new Date() } }, { upsert: true })
        .catch(() => {});
    }
  } catch {}
}


function pickTmdbEnImage(items, fallback = '') {
  if (Array.isArray(items)) {
    const enItem = items.find(x => x && x.file_path && x.iso_639_1 === 'en');
    if (enItem && enItem.file_path) return String(enItem.file_path);
  }
  return String(fallback || '');
}

/** Fill missing or non-English landscape backdrop_path from TMDB for existing catalog pages (throttled). */
let _backdropBackfillAt = 0;
function extractTitleAndYear(rawTitle, releaseDate) {
  const text = String(rawTitle || '').trim();
  let year = null;
  const ym = text.match(/[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]/);
  if (ym) {
    year = parseInt(ym[1], 10);
  } else if (releaseDate) {
    const rm = String(releaseDate).match(/((?:19|20)\d{2})/);
    if (rm) year = parseInt(rm[1], 10);
  }
  let clean = text.replace(/\s*[\(\[]\s*(?:19|20)\d{2}\s*[\)\]]/g, '');
  clean = clean.replace(
    /\s*[\(\[]\s*(?:4k|2160p|1080p|720p|480p|hdrip|web-?dl|webrip|bluray|brrip|cam|dvdrip|telugu|hindi|tamil|malayalam|kannada|english|dual\s*audio|multi\s*audio|dubbed|subbed|uncut)\b[^\)\]]*[\)\]]/gi,
    ''
  );
  clean = clean.replace(/\s+/g, ' ').replace(/^[\s\-:|]+|[\s\-:|]+$/g, '');
  return { cleanTitle: clean || text, year };
}

function normTmdbTitle(s) {
  return String(s || '')
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/&/g, ' and ')
    .replace(/['’`]/g, '')
    .replace(/[^a-z0-9]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function tmdbSimRatio(a, b) {
  if (a === b) return 1.0;
  const m = a.length, n = b.length;
  if (!m || !n) return 0;
  const prev = new Array(n + 1);
  const curr = new Array(n + 1);
  for (let j = 0; j <= n; j++) prev[j] = j;
  for (let i = 1; i <= m; i++) {
    curr[0] = i;
    for (let j = 1; j <= n; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      curr[j] = Math.min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost);
    }
    for (let j = 0; j <= n; j++) prev[j] = curr[j];
  }
  const dist = prev[n];
  return 1 - dist / Math.max(m, n);
}

function pickExactTmdbMatch(results, queryTitle, preferredMediaType, targetYear) {
  const qNorm = normTmdbTitle(queryTitle);
  if (!qNorm) return null;
  const qTokens = qNorm.split(' ');
  const qCompact = qTokens.join('');
  let best = null;
  let bestScore = null;

  for (const item of (Array.isArray(results) ? results : [])) {
    if (!item || typeof item !== 'object') continue;
    const mt = String(item.media_type || preferredMediaType || '').toLowerCase();
    if (mt && mt !== 'movie' && mt !== 'tv') continue;
    const candTitles = [item.title, item.name, item.original_title, item.original_name];
    let tier = 0;
    let sim = 0;
    for (const ct of candTitles) {
      const cNorm = normTmdbTitle(ct);
      if (!cNorm) continue;
      const cTokens = cNorm.split(' ');
      const cCompact = cTokens.join('');
      if (cNorm === qNorm) {
        tier = Math.max(tier, 3);
        sim = 1.0;
        break;
      }
      if (cCompact === qCompact) {
        tier = Math.max(tier, 2);
        sim = Math.max(sim, 0.99);
        continue;
      }
      // Almost-exact spelling variance ONLY when exact same word count (ZERO extra words)
      if (cTokens.length === qTokens.length && qCompact.length >= 5) {
        const r = tmdbSimRatio(qCompact, cCompact);
        if (r >= 0.88) {
          tier = Math.max(tier, 1);
          sim = Math.max(sim, r);
        }
      }
    }
    if (tier === 0) continue;

    const rd = String(item.release_date || item.first_air_date || '');
    const candYear = /^\d{4}/.test(rd) ? parseInt(rd.slice(0, 4), 10) : null;
    let yearScore = 0;
    if (targetYear && candYear) {
      const diff = Math.abs(candYear - targetYear);
      if (diff === 0) yearScore = 3;
      else if (diff === 1) yearScore = 2;
    }
    const mtScore = (preferredMediaType && mt === preferredMediaType) ? 1 : 0;
    const hasBg = item.backdrop_path ? 1 : 0;
    const hasPoster = item.poster_path ? 1 : 0;
    const votes = Number(item.vote_count) || 0;
    const pop = Number(item.popularity) || 0;
    const score = [tier, yearScore, mtScore, hasBg, hasPoster, Math.round(sim * 10000), votes, pop];

    if (!best) {
      best = item;
      bestScore = score;
    } else {
      for (let k = 0; k < score.length; k++) {
        if (score[k] !== bestScore[k]) {
          if (score[k] > bestScore[k]) { best = item; bestScore = score; }
          break;
        }
      }
    }
  }
  return best;
}

async function searchExactTmdbByTitle(tmdbKey, rawTitle, preferredMediaType, releaseDate, timeoutMs) {
  const { cleanTitle, year: targetYear } = extractTitleAndYear(rawTitle, releaseDate);
  if (!cleanTitle) return null;
  const mt = /^(tv|series|web-series)$/i.test(String(preferredMediaType || '')) ? 'tv' : 'movie';
  const endpoints = [];
  if (targetYear) endpoints.push([mt, true]);
  endpoints.push([mt, false]);
  endpoints.push(['multi', false]);

  for (const [ep, useYear] of endpoints) {
    try {
      const u = new URL('https://api.themoviedb.org/3/search/' + ep);
      u.searchParams.set('api_key', tmdbKey);
      u.searchParams.set('query', cleanTitle);
      u.searchParams.set('language', 'en-US');
      u.searchParams.set('include_adult', 'false');
      if (useYear && targetYear) {
        u.searchParams.set(ep === 'movie' ? 'year' : 'first_air_date_year', String(targetYear));
      }
      const sr = await fetch(u.toString(), { signal: AbortSignal.timeout(timeoutMs || 8000) });
      if (!sr.ok) continue;
      const sj = await sr.json();
      const rawRes = Array.isArray(sj.results) ? sj.results : [];
      if (ep !== 'multi') {
        for (const item of rawRes) {
          if (item && typeof item === 'object' && !item.media_type) item.media_type = ep;
        }
      }
      const hit = pickExactTmdbMatch(rawRes, cleanTitle, mt, targetYear);
      if (hit) return hit;
    } catch (_) {}
  }
  return null;
}

async function ensureTmdbBackdrops(db, tmdbKeyOverride) {
  const now = Date.now();
  if (now - _backdropBackfillAt < 10 * 60 * 1000) return; // at most every 10 minutes
  _backdropBackfillAt = now;
  let tmdbKey = String(tmdbKeyOverride || process.env.TMDB_API_KEY || '').trim();
  if (!tmdbKey) {
    try {
      const doc = await db.collection('settings').findOne({ key: 'tmdb_api_key' });
      tmdbKey = String((doc && doc.value) || '').trim();
    } catch (_) {}
  }
  if (!tmdbKey) return;
  try {
    const missing = await db.collection('catalog_pages').find(
      {
        $or: [
          { backdrop_path: { $exists: false } },
          { backdrop_path: null },
          { backdrop_path: '' },
          { backdrop_lang_en_v2: { $ne: true } },
        ],
      },
      { projection: { slug: 1, tmdb_id: 1, media_type: 1, title: 1, poster_path: 1, release_date: 1 } }
    ).limit(100).toArray();
    if (!missing.length) return;
    for (const row of missing) {
      let tid = row.tmdb_id;
      const slug = row.slug || '';
      const rawTitle = String(row.title || '').trim();
      const mt = String(row.media_type || 'movie').toLowerCase();
      let mediaType = (mt === 'tv' || mt === 'series' || mt === 'web-series') ? 'tv' : 'movie';
      try {
        let data = null;
        if (tid) {
          let r = await fetch(
            'https://api.themoviedb.org/3/' + mediaType + '/' + tid + '?api_key=' + encodeURIComponent(tmdbKey) + '&language=en-US',
            { signal: AbortSignal.timeout(8000) }
          );
          if (!r.ok) {
            mediaType = mediaType === 'tv' ? 'movie' : 'tv';
            r = await fetch(
              'https://api.themoviedb.org/3/' + mediaType + '/' + tid + '?api_key=' + encodeURIComponent(tmdbKey) + '&language=en-US',
              { signal: AbortSignal.timeout(8000) }
            );
          }
          if (r.ok) data = await r.json();
        } else if (rawTitle) {
          const hit = await searchExactTmdbByTitle(tmdbKey, rawTitle, mediaType, row.release_date || '', 8000);
          if (hit) { data = hit; tid = hit.id; }
        }
        if (!data) continue;
        let backdrop = data.backdrop_path || '';
        let poster = data.poster_path || '';
        try {
          const mtImg = (data.media_type === 'tv' || mediaType === 'tv') ? 'tv' : 'movie';
          const ir = await fetch('https://api.themoviedb.org/3/' + mtImg + '/' + tid + '/images?api_key=' + encodeURIComponent(tmdbKey) + '&include_image_language=en,null', { signal: AbortSignal.timeout(5000) });
          if (ir.ok) {
            const ij = await ir.json();
            backdrop = pickTmdbEnImage(ij.backdrops, backdrop);
            poster = pickTmdbEnImage(ij.posters, poster);
          }
        } catch (_) {}
        if (!backdrop && !poster) continue;
        const patch = { backdrop_lang_en: true, backdrop_lang_en_v2: true, updated_at: new Date() };
        if (backdrop) patch.backdrop_path = backdrop;
        if (tid && !row.tmdb_id) patch.tmdb_id = Number(tid) || tid;
        if (poster && (!row.poster_path || String(row.poster_path).startsWith('/'))) patch.poster_path = poster;
        if (slug) {
          await db.collection('catalog_pages').updateOne({ slug }, { $set: patch }).catch(() => {});
        } else if (tid) {
          const tidNum = Number(tid);
          const tidQuery = Number.isFinite(tidNum)
            ? { $or: [{ tmdb_id: tidNum }, { tmdb_id: String(tidNum) }, { tmdb_id: tid }] }
            : { tmdb_id: tid };
          await db.collection('catalog_pages').updateMany(tidQuery, { $set: patch }).catch(() => {});
        }
      } catch (_) {}
    }
  } catch (_) {}
}

async function ensureDefaultCategories(db) {
  try {
    const col = db.collection('catalog_categories');
    const count = await col.estimatedDocumentCount().catch(() => 0);
    if (count === 0) {
      const now = new Date();
      await col.updateOne({ slug: 'movies' }, { $setOnInsert: { name: 'Movies', slug: 'movies', created_at: now } }, { upsert: true });
      await col.updateOne({ slug: 'series' }, { $setOnInsert: { name: 'Series', slug: 'series', created_at: now } }, { upsert: true });
    }
  } catch {}
}

function getRequestPath(req) {
  let incoming;
  try {
    incoming = new URL(req.url || '/', 'https://vercel.invalid');
  } catch {
    return { pathname: '/', search: '', searchParams: new URLSearchParams() };
  }

  const searchParams = new URLSearchParams(incoming.search);
  let pathname = '';

  if (searchParams.has('__path')) {
    const rewrittenPath = String(searchParams.get('__path') || '/').trim();
    searchParams.delete('__path');
    pathname = rewrittenPath.startsWith('/') ? rewrittenPath : '/' + rewrittenPath;
  } else {
    const parts = req.query && req.query.path;
    if (Array.isArray(parts) && parts.length) {
      const segments = parts
        .flatMap((p) => String(p).split('/'))
        .filter(Boolean);
      if (segments.length === 1 && segments[0] === 'index') {
        pathname = '/';
      } else if (segments[0] === 'api') {
        pathname = '/' + segments.join('/');
      } else if (API_SUBPATHS.has(segments[0])) {
        pathname = '/api/' + segments.join('/');
      } else {
        pathname = '/' + segments.join('/');
      }
    } else if (typeof parts === 'string' && parts.trim()) {
      const clean = parts.trim().replace(/^\/+/, '');
      const firstSeg = clean.split('/')[0];
      if (clean === 'index') pathname = '/';
      else if (clean.startsWith('api/')) pathname = '/' + clean;
      else if (API_SUBPATHS.has(firstSeg)) pathname = '/api/' + clean;
      else pathname = '/' + clean;
    } else {
      pathname = incoming.pathname || '/';
    }
  }

  if (pathname === '/api/index' || pathname === '/index') {
    pathname = '/';
  } else if (pathname.startsWith('/api/api/')) {
    pathname = '/api/' + pathname.slice('/api/api/'.length);
  } else if (pathname.startsWith('/api/')) {
    const sub = pathname.slice(5).split('/')[0];
    if (!API_SUBPATHS.has(sub)) {
      pathname = pathname.slice(4);
    }
  }

  if (pathname.length > 1) pathname = pathname.replace(/\/+$/, '');
  const qs = searchParams.toString();
  return {
    pathname: pathname || '/',
    search: qs ? '?' + qs : '',
    searchParams,
  };
}

function readJsonBody(req) {
  return new Promise((resolve, reject) => {
    if (req.body && typeof req.body === 'object' && !Buffer.isBuffer(req.body)) {
      return resolve(req.body);
    }
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > 2 * 1024 * 1024) {
        reject(new Error('Request body too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8').trim();
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new Error('Invalid JSON body'));
      }
    });
    req.on('error', reject);
  });
}

function timingSafeEqualStr(a, b) {
  const bufA = Buffer.from(String(a ?? ''), 'utf8');
  const bufB = Buffer.from(String(b ?? ''), 'utf8');
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

async function verifyAdminAuth(req, db) {
  const auth = String(req.headers.authorization || '');
  if (!auth.toLowerCase().startsWith('basic ')) return false;
  let decoded = '';
  try {
    decoded = Buffer.from(auth.slice(6).trim(), 'base64').toString('utf8');
  } catch {
    return false;
  }
  const sep = decoded.indexOf(':');
  if (sep === -1) return false;
  const username = decoded.slice(0, sep);
  const password = decoded.slice(sep + 1);

  const rows = await db
    .collection('settings')
    .find(
      { key: { $in: ['panel_username', 'panel_password_salt', 'panel_password_hash', 'admin_panel_token'] } },
      { projection: { key: 1, value: 1 } },
    )
    .toArray()
    .catch(() => []);
  const map = Object.fromEntries(rows.map((r) => [r.key, r.value]));
  const expectedUser = map.panel_username ? String(map.panel_username) : 'admin';
  if (!timingSafeEqualStr(username, expectedUser)) return false;

  if (map.panel_password_salt && map.panel_password_hash) {
    try {
      const saltBuf = Buffer.from(String(map.panel_password_salt), 'hex');
      const digest = crypto.pbkdf2Sync(Buffer.from(password, 'utf8'), saltBuf, 310000, 32, 'sha256').toString('hex');
      return timingSafeEqualStr(digest, String(map.panel_password_hash));
    } catch {
      return false;
    }
  }

  const token = String(process.env.ADMIN_PANEL_TOKEN || map.admin_panel_token || '').trim();
  if (token && timingSafeEqualStr(password, token)) return true;
  return false;
}

function sendUnauthorized(res) {
  res.statusCode = 401;
  res.setHeader('WWW-Authenticate', 'Basic realm="HITLER YT-Panel"');
  res.setHeader('Content-Type', 'application/json; charset=utf-8');
  res.end(JSON.stringify({ detail: 'Invalid panel username or password' }));
}

function renderBaseLayout({ title = 'HITLER YT', headExtra = '', content = '' }) {
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <meta name="theme-color" content="#07090e">
  <meta name="description" content="HITLER YT — discover anime, movies and series.">
  <meta name="color-scheme" content="dark">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="HITLER YT">
  <link rel="manifest" href="/manifest.json">
  <link rel="icon" href="https://i.imgur.com/Mq3gehr.jpeg">
  <link rel="apple-touch-icon" href="https://i.imgur.com/Mq3gehr.jpeg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700;800&family=Outfit:wght@500;600;700;800;900&display=swap" rel="stylesheet">
  <title>${escapeHtml(title)}</title>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css" media="print" onload="this.media=\'all\'"><noscript><link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css"></noscript>
  <style>
    :root{
      color-scheme:dark;
      --bg:#07090e;--bg-elevated:#0e121b;--bg-card:#121722;--bg-card-hover:#181f2e;
      --line:rgba(255,255,255,.08);--line-strong:rgba(255,255,255,.16);
      --text:#f5f6fa;--muted:#9aa3b5;--accent:#8b5cf6;--accent-2:#22d3ee;
      --green:#22c55e;--red:#ef4444;--accent-soft:rgba(139,92,246,.16);--cyan:#22d3ee;--prime:#22c55e;--danger:#fb7185;
      --radius:16px;--radius-sm:10px;--shadow:0 20px 50px rgba(0,0,0,.48);
      --font:"DM Sans",system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
      --font-display:"Outfit","DM Sans",system-ui,sans-serif;--max:1340px;--pad:4vw;
    }
    *{box-sizing:border-box;margin:0;padding:0}
    html{scroll-behavior:smooth}
    body{margin:0;min-height:100vh;color:var(--text);font:500 15px/1.55 var(--font);
      background:radial-gradient(ellipse 70% 40% at 12% -10%,rgba(139,92,246,.14),transparent 58%),
        radial-gradient(ellipse 55% 35% at 92% 0%,rgba(34,211,238,.09),transparent 55%),var(--bg);
      -webkit-font-smoothing:antialiased}
    h1,h2,h3,h4,.brand-word{font-family:var(--font-display);font-weight:800;letter-spacing:-.02em}
    a{color:inherit;text-decoration:none} button,input,select{font:inherit} img{max-width:100%;display:block}
    .wrap{width:min(100% - 28px,var(--max));margin-inline:auto}
    .topbar{position:sticky;top:0;z-index:80;
      background:rgba(7,9,14,.84);border-bottom:1px solid var(--line)}
    .topbar-inner{width:min(100% - 28px,var(--max));margin:auto;min-height:68px;display:flex;flex-wrap:wrap;
      align-items:center;justify-content:space-between;gap:12px;padding:8px 0}
    .topbar-logo{display:inline-flex;align-items:center;gap:10px;transition:transform .2s ease}
    .topbar-logo:hover{transform:translateY(-1px)}
    .topbar-logo img{display:none!important}
    .brand-lockup{display:inline-flex;align-items:center;gap:10px;max-width:6cm;min-height:1.1cm;max-height:2cm}
    .brand-mark{position:relative;width:32px;height:40px;display:grid;place-items:center;flex:0 0 auto}
    .brand-mark::before{content:"";position:absolute;inset:3px 10px;border-left:2px solid var(--accent);border-right:2px solid var(--accent-2);transform:skewY(-12deg);opacity:.9}
    .brand-mark span{position:relative;font-family:var(--font-display);font-weight:900;font-size:10px;letter-spacing:.16em;
      writing-mode:vertical-rl;text-orientation:mixed;transform:rotate(180deg);
      background:linear-gradient(180deg,var(--accent-2),var(--accent));-webkit-background-clip:text;background-clip:text;color:transparent}
    .brand-word{font-family:var(--font-display);font-size:clamp(.9rem,2.1vw,1.25rem);line-height:1.1;letter-spacing:.20em;font-weight:800;text-transform:uppercase;
      background:linear-gradient(100deg,#fff 8%,#dcd2ff 50%,#22d3ee 92%);-webkit-background-clip:text;background-clip:text;color:transparent;white-space:nowrap}
    .topbar-links{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
    .topbar-links a{padding:8px 15px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
      border:1px solid transparent;transition:color .18s,background .18s,border-color .18s,transform .18s}
    .topbar-links a:hover{color:var(--text);background:rgba(255,255,255,.06);border-color:var(--line)}
    .search-bar{display:flex;align-items:center;gap:12px;background:linear-gradient(160deg,rgba(19,25,38,.94),rgba(12,16,25,.94));
      border:1px solid var(--line-strong);border-radius:18px;padding:6px 8px 6px 18px;margin:18px 0 16px;
      box-shadow:0 12px 32px rgba(0,0,0,.32);transition:border-color .2s,box-shadow .2s}
    .search-bar:focus-within{border-color:rgba(34,211,238,.55);box-shadow:0 0 0 4px rgba(34,211,238,.12),0 12px 32px rgba(0,0,0,.36)}
    .search-bar i{color:var(--accent-2);font-size:16px}
    .search-bar input{flex:1;min-width:0;background:transparent;border:0;outline:0;color:var(--text);font-size:15px;padding:11px 0;font-weight:500}
    .search-bar input::placeholder{color:#6d768a}
    .search-bar button{border:0;border-radius:13px;cursor:pointer;padding:10px 18px;font-weight:800;font-size:13px;
      background:linear-gradient(125deg,var(--accent),var(--accent-2));color:#061019;transition:filter .15s,transform .15s}
    .search-bar button:hover{filter:brightness(1.08);transform:translateY(-1px)}
    .section-head{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:22px 0 14px}
    .section-head h2{font-size:clamp(1.1rem,2.2vw,1.38rem);display:flex;align-items:center;gap:10px;font-weight:900}
    .section-head h2::before{content:"";width:4px;height:1.05em;border-radius:4px;background:linear-gradient(180deg,var(--accent),var(--accent-2))}
    .chip,.cat-nav .chip,select.chip{display:inline-flex;align-items:center;justify-content:center;gap:6px;background:var(--bg-card);border:1px solid var(--line);
      border-radius:999px;padding:9px 16px;font-size:12px;font-weight:700;color:var(--muted);cursor:pointer;
      transition:border-color .15s,color .15s,background .15s,transform .15s}
    .chip:hover,select.chip:hover{color:var(--text);border-color:var(--line-strong);transform:translateY(-1px)}
    .chip.active,.cat-nav .chip.active{color:#061019;border-color:transparent;background:linear-gradient(125deg,var(--accent),var(--accent-2));box-shadow:0 6px 20px rgba(34,211,238,.2)}
    .cat-nav{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 18px}
    .poster-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-top:8px}
    @media(min-width:680px){.poster-grid{grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}}
    @media(min-width:1080px){.poster-grid{grid-template-columns:repeat(4,minmax(0,1fr));gap:18px}}
    .poster-card{position:relative;overflow:hidden;border-radius:14px;background:var(--bg-card);border:1px solid var(--line);
      box-shadow:0 10px 26px rgba(0,0,0,.32);transition:transform .22s cubic-bezier(.2,.8,.2,1),border-color .22s,box-shadow .22s;display:flex;flex-direction:column}
    .poster-card:hover{transform:translateY(-4px);border-color:rgba(34,211,238,.45);box-shadow:0 18px 38px rgba(0,0,0,.48),0 0 22px rgba(139,92,246,.16)}
    .poster-card .card-media{position:relative;overflow:hidden;aspect-ratio:16/9;background:#0e131e}
    .poster-card img{width:100%;height:100%;aspect-ratio:16/9;object-fit:cover;background:#0e131e;transition:transform .35s ease}
    .poster-card:hover img{transform:scale(1.05)}
    .poster-card .play-hint{position:absolute;inset:0;display:grid;place-items:center;background:linear-gradient(180deg,transparent 35%,rgba(7,9,14,.55));opacity:0;transition:opacity .22s;z-index:1}
    .poster-card:hover .play-hint{opacity:1}
    .poster-card .play-hint span{width:44px;height:44px;border-radius:50%;background:linear-gradient(135deg,var(--accent),var(--accent-2));display:grid;place-items:center;color:#061019;font-size:15px;box-shadow:0 8px 22px rgba(0,0,0,.45)}
    .poster-card .badge-row{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
    .poster-card .badge{font-size:10px;font-weight:800;padding:3px 8px;border-radius:6px;letter-spacing:.03em}
    .poster-card .badge-genre{background:linear-gradient(130deg,var(--accent),var(--accent-2));color:#061019}
    .poster-card .badge-rating{background:rgba(34,197,94,.16);color:#4ade80;border:1px solid rgba(34,197,94,.35)}
    .poster-card .info{padding:11px 12px 13px;display:flex;flex-direction:column;gap:3px;flex:1}
    .poster-card .title{font-family:var(--font-display);font-weight:700;font-size:clamp(13px,2.2vw,15px);line-height:1.28;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
    .poster-card .meta{font-size:12px;color:var(--muted);line-height:1.3}
    main{padding:8px 0 88px}
    .footer{text-align:center;color:#6f788c;font-size:12px;padding:24px 0 44px;border-top:1px solid var(--line);margin-top:32px}
    .footer strong{color:var(--muted);font-family:var(--font-display)}
    .muted{color:var(--muted)}

        /* NA Movies Layout + Dual Red & Blue Cinema Palette */
    :root{
      --bg:#08050a;--bg-elevated:#100912;--bg-card:rgba(19,11,18,.92);--bg-card-solid:#130b12;--bg-card-hover:rgba(28,16,28,.96);
      --line:rgba(220,38,38,.2);--line-strong:rgba(59,130,246,.32);
      --text:#ffffff;--muted:#a8a2b3;--accent:#dc2626;--accent-2:#2563eb;--accent-3:#3b82f6;
      --accent-soft:rgba(220,38,38,.18);--cyan:#3b82f6;--green:#22c55e;--red:#ef4444;
    }
    body{
      background:
        radial-gradient(ellipse 72% 42% at 15% -10%,rgba(220,38,38,.18),transparent 58%),
        radial-gradient(ellipse 60% 38% at 88% 0%,rgba(37,99,235,.18),transparent 55%),
        #08050a!important;
      color:#ffffff!important;
    }
    #bg-portrait-scrim{
      background:
        radial-gradient(ellipse 75% 45% at 15% 0%,rgba(220,38,38,.18),transparent 60%),
        radial-gradient(ellipse 65% 42% at 88% 8%,rgba(37,99,235,.18),transparent 58%),
        linear-gradient(180deg,rgba(8,5,10,.82),rgba(8,5,10,.92) 55%,rgba(8,5,10,.98))!important;
    }
    .topbar{
      background:rgba(8,5,10,.86)!important;
      border-bottom:1px solid rgba(220,38,38,.24)!important;
      box-shadow:0 8px 28px rgba(0,0,0,.45),0 1px 0 rgba(37,99,235,.18)!important;
      backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
    }
    .topbar-inner{
      flex-direction:row!important;justify-content:space-between!important;align-items:center!important;
      gap:12px!important;padding:10px 0!important;text-align:left!important;flex-wrap:wrap;
    }
    .brand-lockup{flex-direction:row!important;align-items:center!important;gap:10px!important}
    .brand-mark{display:grid!important;width:30px!important;height:36px!important}
    .brand-mark::before{border-left-color:#dc2626!important;border-right-color:#2563eb!important}
    .brand-mark span{background:linear-gradient(180deg,#ef4444,#3b82f6)!important;-webkit-background-clip:text!important;background-clip:text!important;color:transparent!important}
    .brand-word{
      font-size:clamp(1rem,2.3vw,1.35rem)!important;letter-spacing:.12em!important;
      background:linear-gradient(95deg,#ffffff 12%,#fca5a5 52%,#60a5fa 100%)!important;
      -webkit-background-clip:text!important;background-clip:text!important;color:transparent!important;
    }
    .brand-sub{display:block;font-size:9px!important;letter-spacing:.22em!important;color:#a8a2b3!important}
    .topbar-links{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
    .topbar-links a{padding:7px 14px;border-radius:999px;font-size:12px;font-weight:700;color:#cbd5e1;border:1px solid transparent}
    .topbar-links a:hover{color:#fff;background:rgba(37,99,235,.18);border-color:rgba(59,130,246,.38)}
    .topbar-links a.active{color:#fff!important;background:linear-gradient(135deg,#dc2626,#2563eb)!important;border-color:transparent!important;box-shadow:0 4px 16px rgba(220,38,38,.32),0 2px 12px rgba(37,99,235,.28)}
    .search-bar{
      background:#140b14!important;border:1px solid rgba(59,130,246,.28)!important;border-radius:999px!important;
      padding:5px 6px 5px 16px!important;
    }
    .search-bar:focus-within{border-color:#dc2626!important;box-shadow:0 0 0 3px rgba(220,38,38,.16),0 0 18px rgba(37,99,235,.2)!important}
    .search-bar i{color:#60a5fa!important}
    .search-bar button{background:linear-gradient(135deg,#dc2626,#2563eb)!important;color:#fff!important;border-radius:999px!important}
    .search-bar button:hover{filter:brightness(1.1)}
    .section-head h2::before{background:linear-gradient(180deg,#ef4444,#2563eb)!important}
    .cat-nav{justify-content:flex-start!important;max-width:none!important;margin:0 0 18px!important;gap:8px!important}
    .cat-nav .chip{background:#140b14!important;border:1px solid rgba(59,130,246,.24)!important;color:#e2e8f0!important;padding:8px 16px!important;font-size:12.5px!important}
    .cat-nav .chip:hover{border-color:#dc2626!important;color:#fff!important}
    .cat-nav .chip.active{background:linear-gradient(135deg,#dc2626,#2563eb)!important;color:#fff!important;border-color:transparent!important;box-shadow:0 6px 18px rgba(220,38,38,.3),0 4px 16px rgba(37,99,235,.28)!important}

    /* 2:3 Portrait Poster Cards (6-col desktop / 3-col tablet / 2-col mobile) */
    .poster-grid{
      display:grid!important;
      grid-template-columns:repeat(2,minmax(0,1fr))!important;
      gap:14px!important;
    }
    @media(min-width:640px){.poster-grid{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:16px!important}}
    @media(min-width:1024px){.poster-grid{grid-template-columns:repeat(6,minmax(0,1fr))!important;gap:16px!important}}
    .poster-card{
      border-radius:14px!important;background:#120a12!important;border:1px solid rgba(220,38,38,.18)!important;
      box-shadow:0 10px 26px rgba(0,0,0,.5)!important;overflow:hidden!important;
    }
    .poster-card:hover{
      transform:translateY(-4px)!important;border-color:#3b82f6!important;
      box-shadow:0 18px 36px rgba(0,0,0,.68),0 0 20px rgba(220,38,38,.28),0 0 24px rgba(37,99,235,.26)!important;
    }
    .poster-card .card-media{aspect-ratio:2/3!important;border-radius:0!important;background:#160c16!important}
    .poster-card .card-media img{aspect-ratio:2/3!important;object-fit:cover!important}
    .poster-card .card-media::after{background:linear-gradient(180deg,transparent 55%,rgba(8,5,10,.9) 100%)!important}
    .poster-card .play-hint span{background:linear-gradient(135deg,#dc2626,#2563eb)!important;color:#fff!important}
    .poster-card .badge-rating{background:rgba(8,5,10,.86)!important;border:1px solid rgba(251,191,36,.45)!important;color:#fbbf24!important}
    .poster-card .badge-series{
      position:absolute;top:8px;left:8px;z-index:3;background:linear-gradient(135deg,#dc2626,#b91c1c);color:#fff;
      font-size:9.5px;font-weight:800;letter-spacing:.05em;padding:3px 8px;border-radius:6px;
      box-shadow:0 4px 12px rgba(220,38,38,.45);
    }
    .poster-card .info{padding:10px 10px 12px!important;background:transparent!important}
    .poster-card .title{font-size:13.5px!important;font-weight:700!important;color:#fff!important;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;-webkit-line-clamp:unset!important;display:block!important}
    .poster-card:hover .title{color:#60a5fa!important}
    .poster-card .meta{font-size:11.5px!important;color:#a8a2b3!important}
    .poster-card .badge-genre{background:rgba(37,99,235,.18)!important;color:#93c5fd!important;border:1px solid rgba(59,130,246,.32)!important}
    .btn-yellow,.btn.accent,.btn-accent{background:linear-gradient(135deg,#dc2626,#2563eb)!important;color:#fff!important;border:0!important}
    .btn-yellow:hover,.btn.accent:hover,.btn-accent:hover{filter:brightness(1.1);box-shadow:0 8px 24px rgba(220,38,38,.3),0 6px 20px rgba(37,99,235,.3)!important}
    .pager-bar button.active,.related-pager button.active{background:linear-gradient(135deg,#dc2626,#2563eb)!important;color:#fff!important;box-shadow:0 6px 18px rgba(37,99,235,.32)!important}
    .footer{border-top:1px solid rgba(59,130,246,.2)!important;color:#a8a2b3!important}
    [hidden],#hero-spotlight[hidden],#continue-section[hidden],#trending-section[hidden]{display:none!important}



    /* Enhanced Glassmorphic UI & Smooth Interactions

    /* Streaming-Platform Card & Catalog Look */
    .poster-card{border-radius:16px!important;background:linear-gradient(170deg,rgba(19,25,39,.96),rgba(9,12,20,.98))!important;border:1px solid rgba(255,255,255,.09)!important;box-shadow:0 12px 30px rgba(0,0,0,.42)!important}
    .poster-card:hover{transform:translateY(-4px)!important;border-color:rgba(139,92,246,.55)!important;box-shadow:0 20px 44px rgba(0,0,0,.62),0 0 26px rgba(139,92,246,.2)!important}
    .poster-card .card-media{position:relative;border-radius:14px 14px 0 0!important;border:0!important;box-shadow:none!important}
    .poster-card .card-media::after{content:"";position:absolute;inset:0;background:linear-gradient(180deg,transparent 48%,rgba(7,9,14,.88) 100%);pointer-events:none;z-index:1}
    .poster-card .card-top-badges{justify-content:flex-end!important;z-index:3!important}
    .poster-card .badge-rating{background:rgba(10,14,22,.82)!important;backdrop-filter:blur(8px);border:1px solid rgba(251,191,36,.42)!important;color:#fbbf24!important;font-weight:800!important;border-radius:999px!important;padding:3px 9px!important}
    .poster-card .play-hint{z-index:2!important}
    .poster-card .info{padding:11px 13px 13px!important;gap:5px!important}
    .poster-card .title{font-size:clamp(13.5px,2.1vw,15.5px)!important;font-weight:800!important;letter-spacing:-.01em!important;color:#f8fafc!important}
    .poster-card .card-meta-row{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
    .poster-card .badge-genre{font-size:9.5px!important;padding:2px 8px!important;border-radius:999px!important;letter-spacing:.05em!important}
    .search-bar{border-radius:999px!important;padding:5px 7px 5px 18px!important}
    .search-bar button{border-radius:999px!important;padding:10px 20px!important}
 */
    .topbar{backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);box-shadow:0 8px 28px rgba(0,0,0,.35)}
    .topbar-links a.active{color:#fff;background:rgba(139,92,246,.22);border-color:rgba(139,92,246,.45)}
    .btn,.btn-yellow,.chip,.ext-btn,.side-ep-btn{transition:transform .16s cubic-bezier(.22,1,.36,1),border-color .16s ease,background .16s ease,box-shadow .16s ease}
    .btn:hover,.btn-yellow:hover{box-shadow:0 8px 22px rgba(139,92,246,.28)}

    .btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-height:42px;padding:0 16px;border-radius:11px;
      border:1px solid var(--line-strong);background:var(--bg-card);color:var(--text);cursor:pointer;font-weight:700;font-size:13px}
    .btn:hover{border-color:rgba(34,211,238,.5);transform:translateY(-1px)}
    .btn-yellow,.btn.accent{background:linear-gradient(125deg,var(--accent),var(--accent-2));color:#061019;border:0;font-weight:800;border-radius:11px;padding:10px 16px}
    .card{background:linear-gradient(165deg,rgba(19,24,36,.95),rgba(11,15,23,.95));border:1px solid var(--line);border-radius:var(--radius);box-shadow:0 14px 36px rgba(0,0,0,.3)}
    .related-pager{display:flex;align-items:center;justify-content:center;gap:8px;margin:22px 0;flex-wrap:wrap}
    .related-pager[hidden]{display:none!important}
    .related-pager button{background:var(--bg-card);border:1px solid var(--line-strong);color:var(--text);border-radius:10px;padding:8px 13px;font:700 13px var(--font);cursor:pointer}
    .related-pager button:disabled{opacity:.4;cursor:not-allowed}
    .related-pager button.active{background:linear-gradient(125deg,var(--accent),var(--accent-2));color:#061019;border-color:transparent}
    @media(max-width:600px){
      .wrap,.topbar-inner{width:min(100% - 20px,var(--max))}
      .topbar-links a{padding:7px 11px;font-size:11px}.brand-word{font-size:.82rem;letter-spacing:.14em}.brand-mark{width:24px;height:32px}
    }
    #bg-portrait-wrap{position:fixed;inset:0;z-index:-2;pointer-events:none;overflow:hidden;background:#07090e}
    .bg-portrait-layer{position:absolute;inset:0;background-size:cover;background-position:center 18%;opacity:0;transition:opacity 1.2s ease;saturate(1.1);transform:scale(1.03)}
    .bg-portrait-layer.active{opacity:.24}
    #bg-portrait-scrim{position:fixed;inset:0;z-index:-1;pointer-events:none;background:radial-gradient(ellipse 75% 45% at 15% 0%,rgba(139,92,246,.22),transparent 60%),radial-gradient(ellipse 65% 40% at 88% 10%,rgba(59,130,246,.18),transparent 58%),radial-gradient(ellipse 60% 40% at 50% 100%,rgba(239,68,68,.12),transparent 60%),linear-gradient(180deg,rgba(7,9,14,.76),rgba(7,9,14,.88) 55%,rgba(7,9,14,.96))}

    @media(max-width:600px){
      .topbar-inner{gap:8px!important;padding:8px 0!important}
      .topbar-links{width:100%;justify-content:flex-start;overflow-x:auto;flex-wrap:nowrap;scrollbar-width:none;-webkit-overflow-scrolling:touch;padding-bottom:2px}
      .topbar-links::-webkit-scrollbar{display:none}
      .topbar-links a{flex:0 0 auto;white-space:nowrap}
    }


    /* Centered CineXPro-style header with project branding */
    .topbar-inner{flex-direction:column!important;justify-content:center!important;align-items:center!important;gap:8px!important;padding:12px 0 10px!important;text-align:center}
    .topbar-logo{justify-content:center!important}
    .brand-lockup{flex-direction:column!important;align-items:center!important;gap:4px!important;max-width:none!important;max-height:none!important}
    .brand-mark{display:none!important}
    .brand-word{font-size:clamp(1.35rem,4.5vw,1.9rem)!important;letter-spacing:.14em!important;line-height:1.05!important}
    .brand-sub{font-size:10px;font-weight:700;letter-spacing:.26em;text-transform:uppercase;color:var(--muted);opacity:.88}
    .topbar-links{justify-content:center!important;width:auto!important}

    /* Reference-matched 16:9 landscape card with overlaid badges & clean title/year below */
    .cat-nav{justify-content:center!important;gap:10px!important;margin:0 auto 20px!important;max-width:680px}
    .cat-nav .chip{padding:10px 20px!important;font-size:13px!important;background:#131722!important;border:1px solid rgba(255,255,255,.12)!important}
    .cat-nav .chip.active{background:linear-gradient(125deg,#3b82f6,#8b5cf6)!important;color:#fff!important;box-shadow:0 6px 22px rgba(139,92,246,.38)!important}
    .poster-card{background:transparent!important;border:0!important;box-shadow:none!important;border-radius:0!important}
    .poster-card:hover{transform:translateY(-3px)!important;box-shadow:none!important}
    .poster-card .card-media{border-radius:14px!important;border:1px solid rgba(255,255,255,.12)!important;box-shadow:0 10px 24px rgba(0,0,0,.42)!important}
    .poster-card:hover .card-media{border-color:rgba(139,92,246,.6)!important;box-shadow:0 14px 30px rgba(59,130,246,.22)!important}
    .poster-card .card-badges{position:absolute;left:8px;right:8px;bottom:8px;z-index:3;display:flex;align-items:center;gap:6px;flex-wrap:wrap;pointer-events:none}
    .poster-card .badge-quality{background:rgba(7,9,14,.84);color:#f8fafc;border:1px solid rgba(255,255,255,.24);border-radius:10px;padding:3px 8px;font-size:clamp(8.5px,2vw,10px);font-weight:800;letter-spacing:.03em;line-height:1.25;white-space:normal;word-break:break-word;max-width:100%;}
    .poster-card .badge-genre{background:linear-gradient(125deg,#3b82f6,#8b5cf6);color:#fff;border-radius:999px;padding:3px 10px;font-size:10px;font-weight:800;letter-spacing:.04em;box-shadow:0 4px 12px rgba(59,130,246,.32)}
    .poster-card .info{padding:8px 2px 2px!important;background:transparent!important}
    .poster-card .title{font-size:14px!important;font-weight:700!important;color:#f8fafc!important;margin-bottom:2px!important}
    .poster-card .meta{font-size:12px!important;color:#94a3b8!important}

    

    /* Unified NA Movies Red+Blue Poster Grid & Card Sizing */
    .poster-grid{
      display:grid!important;
      grid-template-columns:repeat(2,minmax(0,1fr))!important;
      gap:12px!important;
      margin-top:10px!important;
    }
    @media(min-width:640px){.poster-grid{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:14px!important}}
    @media(min-width:960px){.poster-grid{grid-template-columns:repeat(5,minmax(0,1fr))!important;gap:16px!important}}
    @media(min-width:1240px){.poster-grid{grid-template-columns:repeat(6,minmax(0,1fr))!important;gap:18px!important}}
    .poster-card{
      position:relative!important;overflow:hidden!important;border-radius:14px!important;
      background:linear-gradient(165deg,rgba(16,20,34,.96),rgba(9,11,19,.98))!important;
      border:1px solid rgba(59,130,246,.22)!important;
      box-shadow:0 10px 24px rgba(0,0,0,.42)!important;
      display:flex!important;flex-direction:column!important;
      transition:transform .22s cubic-bezier(.22,1,.36,1),border-color .22s,box-shadow .22s!important;
    }
    .poster-card:hover{
      transform:translateY(-5px)!important;
      border-color:rgba(220,38,38,.58)!important;
      box-shadow:0 20px 38px rgba(0,0,0,.62),0 0 22px rgba(220,38,38,.22),0 0 18px rgba(37,99,235,.2)!important;
    }
    .poster-card .card-media{
      position:relative!important;overflow:hidden!important;
      aspect-ratio:2/3!important;width:100%!important;
      background:#0b0f1a!important;border:0!important;border-radius:0!important;box-shadow:none!important;
    }
    .poster-card .card-media::after{
      content:"";position:absolute;inset:0;pointer-events:none;z-index:1;
      background:linear-gradient(180deg,rgba(6,8,15,.22) 0%,transparent 32%,transparent 62%,rgba(8,10,18,.84) 100%)!important;
    }
    .poster-card .card-media img,
    .poster-card img{
      width:100%!important;height:100%!important;aspect-ratio:2/3!important;
      object-fit:cover!important;object-position:center top!important;
      background:#0b0f1a!important;display:block!important;transition:transform .36s ease!important;
    }
    .poster-card:hover img{transform:scale(1.05)!important}
    .poster-card .card-top-badges{
      position:absolute!important;top:8px!important;left:8px!important;right:8px!important;z-index:3!important;
      display:flex!important;align-items:center!important;justify-content:space-between!important;gap:6px!important;pointer-events:none!important;
    }
    .poster-card .badge-series{
      background:linear-gradient(135deg,#2563eb,#dc2626)!important;color:#fff!important;
      font-size:9.5px!important;font-weight:800!important;padding:3px 7px!important;border-radius:6px!important;
      letter-spacing:.04em!important;box-shadow:0 4px 12px rgba(37,99,235,.35)!important;
    }
    .poster-card .badge-rating{
      background:rgba(7,9,16,.84)!important;color:#fbbf24!important;
      border:1px solid rgba(251,191,36,.38)!important;border-radius:6px!important;
      padding:3px 7px!important;font-size:10px!important;font-weight:800!important;margin-left:auto!important;
    }
    .poster-card .info{
      padding:10px 11px 12px!important;display:flex!important;flex-direction:column!important;gap:5px!important;flex:1!important;background:transparent!important;
    }
    .poster-card .title{
      font-family:var(--font-display)!important;font-weight:700!important;
      font-size:13.5px!important;line-height:1.28!important;color:#f8fafc!important;
      display:-webkit-box!important;-webkit-line-clamp:2!important;-webkit-box-orient:vertical!important;overflow:hidden!important;margin:0!important;
    }
    .poster-card .card-meta-row{
      display:flex!important;align-items:center!important;justify-content:space-between!important;gap:6px!important;margin-top:auto!important;min-width:0!important;
    }
    .poster-card .meta{font-size:11px!important;font-weight:600!important;color:#94a3b8!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important}
    .poster-card .badge-genre{
      background:linear-gradient(135deg,rgba(37,99,235,.28),rgba(220,38,38,.28))!important;
      border:1px solid rgba(96,165,250,.35)!important;color:#e2e8f0!important;
      border-radius:999px!important;padding:2px 8px!important;font-size:9.5px!important;font-weight:800!important;
      white-space:nowrap!important;max-width:54%!important;overflow:hidden!important;text-overflow:ellipsis!important;flex-shrink:0!important;
    }
    @media(max-width:639px){
      .poster-card{border-radius:11px!important}
      .poster-card .info{padding:8px 9px 10px!important;gap:4px!important}
      .poster-card .title{font-size:12.5px!important}
      .poster-card .meta{font-size:10.5px!important}
      .poster-card .badge-genre{font-size:9px!important;padding:2px 6px!important}
    }

  
    /* Super Clean Red + Blue Cinema UI & Container Alignment */
    :root{
      --bg:#060811!important;
      --bg-elevated:#0b1020!important;
      --bg-card:rgba(13,18,34,.86)!important;
      --bg-card-solid:#0d1222!important;
      --bg-card-hover:rgba(20,28,52,.96)!important;
      --accent:#dc2626!important;
      --accent-2:#3b82f6!important;
      --accent-3:#2563eb!important;
      --text:#f8fafc!important;
      --muted:#cbd5e1!important;
    }
    body{
      background:
        radial-gradient(ellipse 68% 44% at 85% -6%,rgba(37,99,235,.22),transparent 62%),
        radial-gradient(ellipse 60% 40% at 10% 4%,rgba(220,38,38,.18),transparent 60%),
        var(--bg)!important;
      padding-bottom:84px!important;
    }
    .wrap{
      width:min(100% - 36px,var(--max))!important;
      margin-inline:auto!important;
      padding-inline:4px!important;
    }
    .topbar{
      background:rgba(6,8,17,.88)!important;
      border-bottom:1px solid rgba(59,130,246,.22)!important;
    }
    .brand-mark{
      background:linear-gradient(135deg,#dc2626,#2563eb)!important;
      box-shadow:0 8px 22px rgba(37,99,235,.35),0 0 16px rgba(220,38,38,.25)!important;
    }
    .brand-word{
      color:#ffffff!important;
      background:none!important;
      -webkit-background-clip:initial!important;
      background-clip:initial!important;
      text-shadow:0 2px 14px rgba(59,130,246,.38)!important;
    }
    .topbar-links a.active,.btn-accent,.search-bar button,.cat-nav .chip.active,.pager-bar button.active{
      background:linear-gradient(135deg,#dc2626,#2563eb)!important;
      color:#ffffff!important;
      border-color:transparent!important;
      box-shadow:0 6px 20px rgba(37,99,235,.32)!important;
    }
    .search-bar{
      border:1px solid rgba(59,130,246,.28)!important;
      background:rgba(13,18,34,.88)!important;
    }
    .search-bar input{color:#f8fafc!important}
    .search-bar input::placeholder{color:#94a3b8!important}
    .section-head h2{color:#ffffff!important;font-weight:800!important}
    .poster-card .card-meta-row{gap:6px!important;align-items:center!important}
    .poster-card .badge-genre{
      max-width:48%!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;
    }

  
    /* Mobile-First App Polish (< 768px) */
    html,body{max-width:100%;overflow-x:hidden}
    @media(max-width:767px){
      body{padding-bottom:calc(84px + env(safe-area-inset-bottom,0px))!important}
      .wrap{width:calc(100% - 20px)!important;padding-inline:0!important}
      input,select,textarea{font-size:16px!important}
      .topbar-inner{width:calc(100% - 20px)!important;min-height:58px!important;gap:8px!important;padding:8px 0!important}
      .brand-mark{width:32px!important;height:32px!important;border-radius:9px!important}
      .brand-word{font-size:.95rem!important;letter-spacing:.08em!important}
      .topbar-links{
        width:100%!important;flex-wrap:nowrap!important;overflow-x:auto!important;
        -webkit-overflow-scrolling:touch!important;scrollbar-width:none!important;
        padding:4px!important;gap:4px!important;
      }
      .topbar-links::-webkit-scrollbar{display:none}
      .topbar-links a{flex:0 0 auto!important;white-space:nowrap!important;padding:7px 13px!important;font-size:12px!important;min-height:34px!important;display:inline-flex!important;align-items:center!important}
      .search-bar{min-height:46px!important;padding:4px 6px 4px 12px!important;border-radius:14px!important}
      .search-bar button{min-height:38px!important;padding:0 16px!important;border-radius:10px!important;font-size:13px!important}
      .cat-nav{
        flex-wrap:nowrap!important;overflow-x:auto!important;-webkit-overflow-scrolling:touch!important;
        scrollbar-width:none!important;gap:8px!important;margin:0 0 14px!important;padding-bottom:4px!important;
      }
      .cat-nav::-webkit-scrollbar{display:none}
      .cat-nav .chip{flex:0 0 auto!important;white-space:nowrap!important;min-height:36px!important;padding:7px 14px!important;display:inline-flex!important;align-items:center!important}
      .hero-spotlight{min-height:235px!important;border-radius:16px!important;margin:4px 0 16px!important}
      .hero-spotlight .hero-body{padding:16px!important}
      .hero-spotlight h1{font-size:1.3rem!important;line-height:1.2!important}
      .hero-spotlight .btn-accent{min-height:42px!important;padding:10px 16px!important;font-size:13px!important}
      .hero-thumbs{
        flex-wrap:nowrap!important;overflow-x:auto!important;-webkit-overflow-scrolling:touch!important;
        scrollbar-width:none!important;padding:0 16px 14px!important;gap:8px!important;width:100%!important;
      }
      .hero-thumbs::-webkit-scrollbar{display:none}
      .hero-thumb-btn{flex:0 0 auto!important;width:90px!important}
      .trending-grid{gap:10px!important;margin-bottom:18px!important}
      .rank-num{font-size:2.4rem!important;margin-right:-10px!important}
      .rank-poster{border-radius:12px!important}
      .section-head{gap:8px!important;margin:14px 0 10px!important}
      .section-head h2{font-size:1.02rem!important;line-height:1.28!important}
      .poster-grid{gap:10px!important}
      .pager-bar{gap:6px!important;margin:20px 0!important}
      .pager-bar button{min-height:40px!important;min-width:40px!important;padding:8px 12px!important}
      .p4u-bar,.p4u-actions{gap:6px!important}
      .p4u-btn,.p4u-top-btn{min-height:38px!important}
      .p4u-pop{max-width:calc(100vw - 24px)!important;max-height:58vh!important;overflow-y:auto!important}
      .side-ep-btn{min-height:46px!important;padding:10px 12px!important}
    }

  
    /* Landscape-in-Portrait Anti-Cropping + Uniform Top Trending + Compact Footer */
    .poster-card .card-media.is-landscape-art{background:#090d18!important}
    .poster-card .card-media .card-blur-bg{
      position:absolute;inset:-10%;background-size:cover;background-position:center;
      filter:blur(16px) brightness(.45) saturate(1.2);transform:scale(1.1);z-index:0;
    }
    .poster-card .card-media.is-landscape-art img{
      position:relative;z-index:1;object-fit:contain!important;object-position:center center!important;
      background:transparent!important;
    }
    .rank-num{width:38px!important;flex:0 0 38px!important;text-align:right!important}
    .rank-poster{height:152px!important;aspect-ratio:auto!important;width:100%!important}
    @media(max-width:767px){.rank-poster{height:112px!important}.rank-num{width:28px!important;flex:0 0 28px!important}}
    .rank-poster .rank-overlay{background:linear-gradient(180deg,transparent 15%,rgba(4,6,14,.94) 100%)!important}
    body{padding-bottom:44px!important}
    .footer{margin-top:24px!important;padding:18px 0!important}
    #pushNotifyBtn,.notify-fab,[id*="notify"][style*="fixed"]{
      right:auto!important;left:14px!important;bottom:14px!important;z-index:40!important;
    }

  
    

  </style>
  ${headExtra}
<script src="https://cdn.jsdelivr.net/npm/movi-player@0.4.1/dist/element.global.js" crossorigin="anonymous"></script>
</head>
<body>
<div id="bg-portrait-wrap" aria-hidden="true">
  <div class="bg-portrait-layer" id="bgLayerA"></div>
  <div class="bg-portrait-layer" id="bgLayerB"></div>
</div>
<div id="bg-portrait-scrim" aria-hidden="true"></div>
<header class="topbar">
  <div class="topbar-inner">
    <a class="topbar-logo" href="/" title="HITLER YT Home">
      <span class="brand-lockup">
        <span class="brand-mark" style="padding:0;overflow:hidden"><img src="https://i.imgur.com/Mq3gehr.jpeg" alt="HITLER YT" style="width:100%;height:100%;object-fit:cover;border-radius:inherit"></span>
        <span class="brand-word">HITLER YT</span><span class="brand-sub">MOVIES · SERIES · BEYOND LIMITS</span>
      </span>
    </a>
    <nav class="topbar-links" aria-label="Primary">
      <a href="/">Home</a>
      <a href="/search">Search</a>
      <a href="/?category=movies">Movies</a>
      <a href="/?category=series">Series</a>
      <a href="/app">Install App</a>
    </nav>
  </div>
</header>
<main class="wrap">${content}</main>
<footer class="footer wrap"><strong>HITLER YT</strong> · Stream &amp; download with speed and clarity</footer>
<script>
(function initLatestPortraitBackground(){
  const layerA = document.getElementById('bgLayerA');
  const layerB = document.getElementById('bgLayerB');
  if (!layerA || !layerB) return;
  const toPoster = (p) => (!p ? '' : (String(p).startsWith('http') ? p : ('https://image.tmdb.org/t/p/w780' + p)));
  const dayOf = (item) => {
    const raw = item && (item.created_at || item.updated_at || item.published_at || '');
    const m = String(raw).match(/^(\d{4}-\d{2}-\d{2})/);
    return m ? m[1] : '';
  };
  function startRotation(items) {
    if (!Array.isArray(items) || !items.length) return;
    const withPoster = items.filter(x => x && x.poster_path);
    if (!withPoster.length) return;
    const days = withPoster.map(dayOf).filter(Boolean).sort().reverse();
    let pool = withPoster;
    if (days.length) {
      const latestDay = days[0];
      const sameDay = withPoster.filter(x => dayOf(x) === latestDay);
      if (sameDay.length) pool = sameDay;
    } else {
      pool = withPoster.slice(0, 6);
    }
    const urls = [...new Set(pool.map(x => toPoster(x.poster_path)).filter(Boolean))];
    if (!urls.length) return;
    let useA = true, lastUrl = '';
    const showNext = () => {
      let pick = urls[0];
      if (urls.length > 1) {
        const candidates = urls.filter(u => u !== lastUrl);
        pick = candidates[Math.floor(Math.random() * candidates.length)] || urls[0];
      }
      lastUrl = pick;
      const active = useA ? layerA : layerB;
      const other = useA ? layerB : layerA;
      active.style.backgroundImage = 'url("' + pick.replace(/"/g, '\\"') + '")';
      active.classList.add('active');
      other.classList.remove('active');
      useA = !useA;
    };
    showNext();
    if (urls.length > 1) setInterval(showNext, 6000);
  }
  if (Array.isArray(window.__INITIAL_CATALOG__) && window.__INITIAL_CATALOG__.length) {
    startRotation(window.__INITIAL_CATALOG__);
  } else {
    fetch('/api/catalog', { cache: 'no-store' })
      .then(r => r.ok ? r.json() : null)
      .then(d => {
        const list = d && (Array.isArray(d.items) ? d.items : (Array.isArray(d) ? d : []));
        if (list && list.length) startRotation(list);
      })
      .catch(() => {});
  }
})();
</script>

  <button type="button" class="notify-fab" id="notifyEnableBtn" hidden aria-label="Enable notifications">
    <span>🔔</span><span id="notifyEnableLabel">Notify Me</span>
  </button>
<script>
(function initSiteNotifications(){
  if (!('Notification' in window)) return;
  const btn = document.getElementById('notifyEnableBtn');
  const SEEN_KEY = 'site_notify_seen_ts_v1';
  let pollTimer = null;

  function syncBtnVisibility() {
    if (!btn) return;
    const isFs = !!(document.fullscreenElement || document.webkitFullscreenElement || document.querySelector('.p4u-stage.is-pseudo-fs'));
    const granted = Notification.permission === 'granted';
    btn.hidden = granted || isFs;
  }

  function showSiteToast(msg) {
    const t = document.getElementById('toast');
    const m = document.getElementById('toast-message');
    if (t && m) {
      m.textContent = msg;
      t.classList.add('active');
      clearTimeout(showSiteToast._t);
      showSiteToast._t = setTimeout(() => t.classList.remove('active'), 2600);
    }
  }

  function fireBrowserNotification(item) {
    if (Notification.permission !== 'granted' || !item || !item.slug) return;
    const title = '🆕 ' + (item.title || 'New Update');
    const groupHint = item.latest_group ? (item.latest_group + ' • ') : '';
    const countHint = item.group_count ? (item.group_count + ' groups • ') : '';
    const body = groupHint + countHint + 'Tap to Watch & Download';
    let icon = '/static/images/poster.jpg';
    if (item.poster_path) icon = String(item.poster_path).startsWith('http') ? item.poster_path : ('https://image.tmdb.org/t/p/w342' + item.poster_path);
    else if (item.backdrop_path) icon = String(item.backdrop_path).startsWith('http') ? item.backdrop_path : ('https://image.tmdb.org/t/p/w500' + item.backdrop_path);
    const targetUrl = '/title/' + encodeURIComponent(item.slug);
    try {
      const n = new Notification(title, { body, icon, tag: 'upd-' + item.slug + '-' + (item.ts || '') });
      n.onclick = () => { window.focus(); window.location.href = targetUrl; n.close(); };
    } catch (_) {}
  }

  async function checkLatestUpdates(seedOnly) {
    try {
      const r = await fetch('/api/updates/latest', { cache: 'no-store' });
      if (!r.ok) return;
      const d = await r.json();
      const items = (d && Array.isArray(d.items)) ? d.items : [];
      if (!items.length) return;
      const newestTs = Math.max(...items.map(x => Number(x.ts) || 0));
      let seenTs = Number(localStorage.getItem(SEEN_KEY) || 0);
      if (!seenTs || seedOnly) {
        if (newestTs > 0) localStorage.setItem(SEEN_KEY, String(newestTs));
        return;
      }
      const fresh = items.filter(x => (Number(x.ts) || 0) > seenTs).sort((a, b) => (a.ts || 0) - (b.ts || 0));
      if (fresh.length) {
        fresh.slice(-2).forEach(fireBrowserNotification);
        localStorage.setItem(SEEN_KEY, String(newestTs));
      }
    } catch (_) {}
  }

  function startPoller() {
    if (Notification.permission !== 'granted') return;
    if (!localStorage.getItem(SEEN_KEY)) checkLatestUpdates(true);
    if (!pollTimer) pollTimer = setInterval(() => checkLatestUpdates(false), 30000);
  }

  btn?.addEventListener('click', async () => {
    if (Notification.permission === 'denied') {
      showSiteToast('Notifications blocked in browser settings — allow them to get updates.');
      return;
    }
    try {
      const perm = await Notification.requestPermission();
      syncBtnVisibility();
      if (perm === 'granted') {
        await checkLatestUpdates(true);
        startPoller();
        showSiteToast('Notifications enabled for new pages & groups!');
        try {
          new Notification('🔔 Notifications Enabled', {
            body: 'You will be notified when new pages or episode groups are added.',
          });
        } catch (_) {}
      }
    } catch (_) {}
  });

  document.addEventListener('fullscreenchange', syncBtnVisibility);
  document.addEventListener('webkitfullscreenchange', syncBtnVisibility);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && Notification.permission === 'granted') {
      checkLatestUpdates(false);
    }
  });

  syncBtnVisibility();
  if (Notification.permission === 'granted') startPoller();
})();
</script>

<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script>
(function initTelegramMiniApp(){
  try {
    const tg = window.Telegram && window.Telegram.WebApp;
    const inTelegram = !!(tg && ((tg.initData && String(tg.initData).length > 0) || (tg.platform && tg.platform !== 'unknown')));
    if (inTelegram) {
      tg.ready();
      tg.expand();
      try { tg.setHeaderColor('#07090e'); } catch (_) {}
      try { tg.setBackgroundColor('#07090e'); } catch (_) {}
      if (tg.BackButton) {
        if (location.pathname !== '/' && location.pathname !== '') {
          tg.BackButton.show();
          tg.BackButton.onClick(() => {
            if (history.length > 1) history.back();
            else location.href = '/';
          });
        } else {
          tg.BackButton.hide();
        }
      }
      document.documentElement.classList.add('in-miniapp');

      function saveVerifiedToken(tok, exp) {
        if (!tok) return;
        try {
          localStorage.setItem('_ma_sa_token', String(tok));
          if (exp) localStorage.setItem('_ma_sa_exp', String(exp));
        } catch (_) {}
      }
      function getSavedVerifiedToken() {
        try {
          var tok = localStorage.getItem('_ma_sa_token') || '';
          var exp = Number(localStorage.getItem('_ma_sa_exp') || 0);
          if (!tok) return '';
          if (exp && Math.floor(Date.now() / 1000) >= exp) {
            localStorage.removeItem('_ma_sa_token');
            localStorage.removeItem('_ma_sa_exp');
            return '';
          }
          return tok;
        } catch (_) { return ''; }
      }
      function withSaParam(urlStr, tok) {
        if (!tok || !urlStr) return urlStr;
        try {
          var u = new URL(urlStr, location.origin);
          if (!u.searchParams.get('sa')) u.searchParams.set('sa', tok);
          return u.pathname + u.search + u.hash;
        } catch (_) {
          return urlStr + (urlStr.indexOf('?') >= 0 ? '&' : '?') + 'sa=' + encodeURIComponent(tok);
        }
      }

      try {
        var urlSa = new URLSearchParams(location.search).get('sa');
        if (urlSa) saveVerifiedToken(urlSa, 0);
      } catch (_) {}

      function launchExternalShortlinkInChrome(shortUrl, token, targetPath) {
        function openChromeNow() {
          try {
            if (tg && typeof tg.openLink === 'function') {
              tg.openLink(shortUrl, { try_instant_view: false });
              return true;
            }
          } catch (_) {}
          try {
            if (/Android/i.test(navigator.userAgent || '')) {
              var noScheme = shortUrl.replace(/^https?:\/\//i, '');
              var scheme = /^http:/i.test(shortUrl) ? 'http' : 'https';
              location.href = 'intent://' + noScheme + '#Intent;scheme=' + scheme + ';package=com.android.chrome;S.browser_fallback_url=' + encodeURIComponent(shortUrl) + ';end';
              return true;
            }
          } catch (_) {}
          window.open(shortUrl, '_blank', 'noopener');
          return false;
        }
        openChromeNow();

        var ov = document.getElementById('miniappShortlinkOverlay');
        if (ov) ov.remove();
        ov = document.createElement('div');
        ov.id = 'miniappShortlinkOverlay';
        ov.style.cssText = 'position:fixed;inset:0;z-index:99999;background:rgba(7,9,14,.92);backdrop-filter:blur(10px);display:grid;place-items:center;padding:20px;font-family:system-ui,-apple-system,sans-serif;color:#f5f6fa;text-align:center';
        ov.innerHTML =
          '<div style="max-width:400px;width:100%;padding:26px 20px;border-radius:18px;background:#121722;border:1px solid rgba(255,255,255,.14);box-shadow:0 20px 50px rgba(0,0,0,.6)">' +
          '<div style="font-size:1.15rem;font-weight:800;margin-bottom:8px">🔐 Verify in Chrome</div>' +
          '<div style="font-size:.9rem;color:#9aa3b5;line-height:1.5;margin-bottom:16px">Shortlink opened in Chrome. Complete verification there, then return here to unlock automatically.</div>' +
          '<button id="maOpenChromeBtn" type="button" style="width:100%;padding:12px 16px;border:0;border-radius:12px;background:linear-gradient(135deg,#8b5cf6,#22d3ee);color:#fff;font-weight:700;font-size:.95rem;cursor:pointer;margin-bottom:10px">🌐 Open in Chrome</button>' +
          '<button id="maCheckVerifyBtn" type="button" style="width:100%;padding:11px 16px;border:1px solid rgba(255,255,255,.16);border-radius:12px;background:rgba(255,255,255,.07);color:#f5f6fa;font-weight:700;font-size:.92rem;cursor:pointer;margin-bottom:8px">✅ I\'ve Verified — Continue</button>' +
          '<button id="maCancelVerifyBtn" type="button" style="width:100%;padding:9px 14px;border:0;border-radius:10px;background:transparent;color:#9aa3b5;font-size:.86rem;cursor:pointer">Cancel</button>' +
          '<div id="maVerifyMsg" style="margin-top:8px;font-size:.82rem;color:#22d3ee;min-height:18px">Waiting for Chrome verification…</div>' +
          '</div>';
        document.body.appendChild(ov);

        var msgEl = document.getElementById('maVerifyMsg');
        var stopped = false;
        var timer = null;
        function cleanup() {
          stopped = true;
          if (timer) clearInterval(timer);
          document.removeEventListener('visibilitychange', onVis);
          window.removeEventListener('focus', onFocus);
          ov.remove();
        }
        async function poll(manual) {
          if (stopped || !token) return;
          try {
            var r = await fetch('/api/shortener/status?token=' + encodeURIComponent(token), { cache: 'no-store', credentials: 'include' });
            var d = r.ok ? await r.json() : null;
            if (d && d.verified) {
              var vTok = d.token || token;
              saveVerifiedToken(vTok, d.expires_at);
              cleanup();
              location.href = withSaParam(d.target || targetPath || '/', vTok);
              return;
            }
            if (manual && msgEl) msgEl.textContent = '⏳ Not verified yet — finish the shortlink in Chrome first.';
          } catch (_) {}
        }
        function onVis() { if (!document.hidden) poll(false); }
        function onFocus() { poll(false); }
        document.getElementById('maOpenChromeBtn').onclick = openChromeNow;
        document.getElementById('maCheckVerifyBtn').onclick = function(){ poll(true); };
        document.getElementById('maCancelVerifyBtn').onclick = cleanup;
        document.addEventListener('visibilitychange', onVis);
        window.addEventListener('focus', onFocus);
        timer = setInterval(function(){ if (!document.hidden) poll(false); }, 2500);
      }

      document.addEventListener('click', (e) => {
        const a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!a) return;
        const href = a.getAttribute('href') || '';
        if (!href || href === '#') return;
        if (/^https?:\/\/t\.me\//i.test(href) && typeof tg.openTelegramLink === 'function') {
          e.preventDefault();
          tg.openTelegramLink(href);
          return;
        }
        const isTitleOrWatch = /^\/(?:title\/|watch(?:\/|\?|$))/i.test(href) || (href.startsWith(location.origin) && /^\/(?:title\/|watch(?:\/|\?|$))/i.test(new URL(href, location.origin).pathname));
        if (isTitleOrWatch) {
          e.preventDefault();
          (async () => {
            try {
              const u = new URL(href, location.origin);
              const targetPath = u.pathname + u.search;
              const savedTok = getSavedVerifiedToken();
              const resUrl = '/api/shortener/resolve?miniapp=1&target=' + encodeURIComponent(targetPath) + (savedTok ? '&sa=' + encodeURIComponent(savedTok) : '');
              const r = await fetch(resUrl, {
                cache: 'no-store',
                credentials: 'include',
                headers: savedTok ? { 'X-Site-Access': savedTok } : {},
              });
              const d = r.ok ? await r.json() : null;
              if (d && !d.authorized && d.short_url) {
                launchExternalShortlinkInChrome(d.short_url, d.token || '', targetPath);
                return;
              }
              const useTok = (d && d.token) || savedTok;
              if (useTok) {
                location.href = withSaParam(href, useTok);
                return;
              }
            } catch (_) {}
            location.href = href;
          })();
          return;
        }

        const isExternal = /^https?:\/\//i.test(href) && !href.startsWith(location.origin) && !/\/stream\/|\/watch\//i.test(href);
        const isShortGate = /\/get-key-start/i.test(href);
        const isDl = isExternal || isShortGate || a.hasAttribute('download') || /\/dl\//i.test(href) || (a.classList && a.classList.contains('cf-media-btn') && !a.classList.contains('watch-btn'));
        if (isDl && typeof tg.openLink === 'function') {
          e.preventDefault();
          try {
            const abs = new URL(href, location.origin).toString();
            tg.openLink(abs, { try_instant_view: false });
          } catch (_) {
            tg.openLink(href, { try_instant_view: false });
          }
        }
      });

      async function buildCurrentPayload() {
        const fullPath = (location.pathname || '/') + (location.search || '');
        if (!fullPath || fullPath === '/') return 'web';
        try {
          const b64 = btoa(unescape(encodeURIComponent(fullPath))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
          if (b64.length <= 60) return 'p_' + b64;
          const hr = await fetch('/api/miniapp/handoff', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: fullPath }),
          });
          const hd = hr.ok ? await hr.json() : null;
          if (hd && hd.code) return 'h_' + hd.code;
        } catch (_) {}
        return 'web';
      }

      // Silent background FSub check: no overlay/links inside Mini App; redirect to bot /start if not joined
      (async function checkFsubInBackground() {
        try {
          const sr = await fetch('/api/site-settings', { cache: 'no-store' });
          const st = sr.ok ? await sr.json() : null;
          if (!st || !st.miniapp_fsub_enabled || !tg.initData) return;
          const r = await fetch('/api/miniapp/check-fsub', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ initData: tg.initData }),
          });
          const data = r.ok ? await r.json() : null;
          if (!data || data.ok === true || !Array.isArray(data.missing) || data.missing.length === 0) return;
          const bot = String((data && data.bot) || st.miniapp_bot_username || '').replace(/^@+/, '').trim();
          if (!bot) return;
          const payload = await buildCurrentPayload();
          const botUrl = 'https://t.me/' + encodeURIComponent(bot) + '?start=' + encodeURIComponent(payload);
          if (typeof tg.openTelegramLink === 'function') {
            tg.openTelegramLink(botUrl);
            setTimeout(() => { try { tg.close(); } catch (_) {} }, 250);
          } else {
            window.location.replace(botUrl);
          }
        } catch (_) {}
      })();
      return;
    }

    if (location.pathname.startsWith('/panel') || location.pathname.startsWith('/admin') || location.pathname.startsWith('/login') || location.pathname.startsWith('/api') || new URLSearchParams(location.search).has('ext')) return;
    fetch('/api/site-settings', { cache: 'no-store' })
      .then(r => r.ok ? r.json() : null)
      .then(async (s) => {
        if (!s || !s.miniapp_force || !s.miniapp_bot_username) return;
        const bot = String(s.miniapp_bot_username).replace(/^@+/, '').trim();
        if (!bot) return;
        const fullPath = (location.pathname || '/') + (location.search || '');
        let payload = 'web';
        if (fullPath && fullPath !== '/') {
          try {
            const b64 = btoa(unescape(encodeURIComponent(fullPath))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
            if (b64.length <= 60) {
              payload = 'p_' + b64;
            } else {
              const hr = await fetch('/api/miniapp/handoff', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ path: fullPath }),
              });
              const hd = hr.ok ? await hr.json() : null;
              if (hd && hd.code) payload = 'h_' + hd.code;
            }
          } catch (_) {}
        }
        const targetUrl = 'https://t.me/' + encodeURIComponent(bot) + '?start=' + encodeURIComponent(payload);
        const overlay = document.createElement('div');
        overlay.style.cssText = 'position:fixed;inset:0;z-index:99999;background:#07090e;color:#f8fafc;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;padding:24px;text-align:center;font-family:system-ui,-apple-system,sans-serif';
        overlay.innerHTML = '<div style="font-size:20px;font-weight:800">Opening in Telegram Mini App…</div><div style="font-size:13px;color:#9aa3b5;max-width:340px">This website is available inside Telegram. Tap below if you are not redirected automatically.</div><a href="' + targetUrl + '" style="padding:12px 22px;border-radius:999px;background:linear-gradient(125deg,#3b82f6,#8b5cf6);color:#fff;font-weight:800;text-decoration:none">Open in Telegram</a>';
        document.body.appendChild(overlay);
        window.location.replace(targetUrl);
      })
      .catch(() => {});
  } catch (_) {}
  if ('serviceWorker' in navigator && !(window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData)) {
    navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function(){});
  }
})();
</script>
<script>
(function(){
  if (window.__ottPrewarmBound) return;
  window.__ottPrewarmBound = true;
  const warmed = new Set();
  function prewarmCode(code) {
    if (!code || warmed.has(code)) return;
    warmed.add(code);
    try {
      fetch('/api/prewarm/' + encodeURIComponent(code), { method: 'GET', priority: 'low', keepalive: true }).catch(function(){});
      fetch('/api/tracks/' + encodeURIComponent(code), { method: 'GET', priority: 'low' }).catch(function(){});
    } catch (_) {}
  }
  window.__ottPrewarmCode = prewarmCode;
  function onLinkHover(e) {
    const a = e.target && e.target.closest ? e.target.closest('a[href*="/watch/"]') : null;
    if (!a) return;
    const m = (a.getAttribute('href') || '').match(/\\/watch\\/([A-Za-z0-9_-]{3,64})/);
    if (m) prewarmCode(m[1]);
  }
  document.addEventListener('pointerenter', onLinkHover, true);
  document.addEventListener('touchstart', onLinkHover, { passive: true, capture: true });
})();
</script>
</body>
</html>`;
}

function pagePosterPath(p) {
  if (!p) return '/static/images/poster.jpg';
  return String(p).startsWith('http') ? p : `https://image.tmdb.org/t/p/w780${p}`;
}

function renderIndexHtml(initialItems, initialCategories, queryStr = '') {
  const content = `
<form class="search-bar" action="/search" method="get">
  <i class="fa-solid fa-magnifying-glass" aria-hidden="true"></i>
  <input name="q" value="${escapeHtml(queryStr)}" placeholder="Search your favourite content…" autocomplete="off">
  <button type="submit">Search</button>
</form>

<div class="section-head" id="catalog">
  <h2>Catalog</h2>
  <span class="chip" id="result-count">Loading…</span>
</div>
<div class="cat-nav" id="category-nav"></div>

<div class="poster-grid" id="catalog-grid">
  <p class="muted" style="grid-column:1/-1;padding:40px 0;text-align:center">Loading titles…</p>
</div>
<div class="related-pager catalog-pager" id="catalogPager" hidden></div>

<script>
window.__INITIAL_CATALOG__ = ${safeJsonForScript(initialItems)};
window.__INITIAL_CATEGORIES__ = ${safeJsonForScript(initialCategories)};
(async () => {
  const q = new URLSearchParams(location.search).get('q') || '';
  let category = new URLSearchParams(location.search).get('category') || '';

  const nav = document.getElementById('category-nav');
  const makeChip = (label, slug) => {
    const b = document.createElement('button');
    b.className = 'chip' + (category === slug ? ' active' : '');
    b.textContent = label;
    b.onclick = () => {
      category = slug;
      const url = new URL(location.href);
      if (slug) url.searchParams.set('category', slug); else url.searchParams.delete('category');
      if (q) url.searchParams.set('q', q); else url.searchParams.delete('q');
      history.replaceState(null, '', url);
      load();
      nav.querySelectorAll('.chip').forEach(c => c.classList.remove('active'));
      b.classList.add('active');
    };
    return b;
  };

  function renderCategories(catList) {
    nav.innerHTML = '';
    nav.append(makeChip('All', ''));
    const seen = new Set();
    for (const c of (catList || [])) {
      if (!c || !c.slug || seen.has(c.slug)) continue;
      seen.add(c.slug);
      nav.append(makeChip(c.name || c.slug, c.slug));
    }
  }

  if (Array.isArray(window.__INITIAL_CATEGORIES__) && window.__INITIAL_CATEGORIES__.length) {
    renderCategories(window.__INITIAL_CATEGORIES__);
  } else {
    renderCategories([{ name: 'Movies', slug: 'movies' }, { name: 'Series', slug: 'series' }]);
  }

  // Refresh categories in background without blocking initial catalog paint
  fetch('/api/categories', { cache: 'no-store' })
    .then(r => r.ok ? r.json() : null)
    .then(cats => { if (cats && Array.isArray(cats.items) && cats.items.length) renderCategories(cats.items); })
    .catch(() => {});

  function qualityLine(p) {
    const type = (p.media_type || 'movie').toLowerCase();
    const parts = ['WEB-DL', '[Hindi]', '1080p 720p & 480p', '[x264/HEVC]'];
    if (type === 'tv' || type === 'series') parts.push('| [Series]');
    else parts.push('| Full Movie');
    if (p.overview && p.overview.length > 10) {
      const short = p.overview.replace(/\\s+/g, ' ').trim().slice(0, 60);
      if (short.length > 15) return short + (p.overview.length > 60 ? '…' : '');
    }
    return parts.join(' ');
  }

  
  // Fill missing landscape backdrops from TMDB for all published home grid cards
  async function fillMissingBackdrops() {
    const imgs = Array.from(document.querySelectorAll('#catalog-grid img[data-needs-backdrop="1"]'));
    if (!imgs.length) return;
    const BATCH = 6;
    for (let i = 0; i < imgs.length; i += BATCH) {
      await Promise.all(imgs.slice(i, i + BATCH).map(async (img) => {
        const id = img.dataset.tmdbId || '';
        const title = img.dataset.title || '';
        const slug = img.dataset.slug || '';
        const mt = (img.dataset.mediaType || 'movie').toLowerCase() === 'tv' ? 'tv' : 'movie';
        if (!id && !title) return;
        try {
          const qs = new URLSearchParams({ type: mt });
          if (id) qs.set('id', id);
          if (title) qs.set('title', title);
          if (slug) qs.set('slug', slug);
          const r = await fetch('/api/tmdb-backdrop?' + qs.toString(), { cache: 'force-cache' });
          if (!r.ok) return;
          const d = await r.json();
          if (d && d.backdrop_path) {
            img.src = d.backdrop_path.startsWith('http') ? d.backdrop_path : ('https://image.tmdb.org/t/p/w1280' + d.backdrop_path);
            img.removeAttribute('data-needs-backdrop');
            if (Array.isArray(window.__INITIAL_CATALOG__)) {
              const hit = window.__INITIAL_CATALOG__.find(x => x && x.slug === slug);
              if (hit) hit.backdrop_path = d.backdrop_path;
            }
          }
        } catch (e) {}
      }));
    }
  }

  function renderItems(items) {
    const el = document.getElementById('catalog-grid');
    const countEl = document.getElementById('result-count');
    el.innerHTML = '';
    const list = Array.isArray(items) ? items : [];
    countEl.textContent = list.length ? list.length + ' titles' : '0 titles';

    if (!list.length) {
      el.innerHTML = '<p class="muted" style="grid-column:1/-1;padding:40px 0;text-align:center">No titles found. Publish movies or series from the bot or the panel.</p>';
      return;
    }

    const pager = document.getElementById('catalogPager');
    const PER_PAGE = 12;
    let catalogPage = 1;
    const maxPages = Math.max(1, Math.ceil(list.length / PER_PAGE));
    const drawPage = () => {
      el.innerHTML = '';
      for (const p of list.slice((catalogPage - 1) * PER_PAGE, catalogPage * PER_PAGE)) {
      const a = document.createElement('a');
      a.className = 'poster-card';
      a.href = '/title/' + encodeURIComponent(p.slug);
      const img = document.createElement('img');
      img.loading = 'lazy';
      img.decoding = 'async';
      // Landscape on home from TMDB backdrop (w1280); portrait poster only as last fallback
      function tmdbImg(path, size) {
        if (!path) return '';
        if (String(path).startsWith('http')) return path;
        return 'https://image.tmdb.org/t/p/' + size + path;
      }
      let homeSrc = tmdbImg(p.poster_path, 'w500') || tmdbImg(p.backdrop_path, 'w780');
      if (!homeSrc && (p.tmdb_id || p.title)) {
        img.dataset.needsBackdrop = '1';
        if (p.tmdb_id) img.dataset.tmdbId = String(p.tmdb_id);
        if (p.title) img.dataset.title = String(p.title);
        if (p.slug) img.dataset.slug = String(p.slug);
        img.dataset.mediaType = String(p.media_type || 'movie');
      }
      if (!homeSrc) homeSrc = tmdbImg(p.poster_path, 'w780') || '/static/images/poster.jpg';
      img.src = homeSrc;
      img.alt = p.title || 'Poster';
      const media = document.createElement('div');
      media.className = 'card-media';
      const play = document.createElement('div'); play.className = 'play-hint'; play.innerHTML = '<span>▶</span>';
      const rVal = Number(p && p.rating);
      if (Number.isFinite(rVal) && rVal > 0) {
        const topBadges = document.createElement('div');
        topBadges.className = 'card-top-badges';
        const rPill = document.createElement('span'); rPill.className = 'badge-rating'; rPill.textContent = '★ ' + rVal.toFixed(1);
        topBadges.appendChild(rPill);
        media.append(img, play, topBadges);
      } else {
        media.append(img, play);
      }
      const info = document.createElement('div');
      info.className = 'info';
      const t = document.createElement('div');
      t.className = 'title';
      t.textContent = p.title || 'Untitled';
      const metaRow = document.createElement('div');
      metaRow.className = 'card-meta-row';
      const m = document.createElement('div');
      m.className = 'meta';
      const year = (p.release_date || p.first_air_date || '').toString().slice(0, 4);
      const kind = String(p.media_type || '').toLowerCase() === 'tv' ? 'SERIES' : 'MOVIE';
      m.textContent = [year, kind].filter(Boolean).join(' · ');
      metaRow.appendChild(m);
      if (Array.isArray(p.genres) && p.genres.length) {
        const g = document.createElement('span'); g.className = 'badge-genre'; g.textContent = String(p.genres[0]).toUpperCase();
        metaRow.appendChild(g);
      }
      if (Array.isArray(item.languages) && item.languages.length) { const lDiv = document.createElement('div'); lDiv.className = 'meta'; lDiv.style.fontSize = '11px'; lDiv.style.color = '#93c5fd'; lDiv.textContent = '🌐 ' + item.languages.slice(0, 3).join(', '); info.append(t, metaRow, lDiv); } else { info.append(t, metaRow); }
      a.append(media, info);
      el.append(a);
      }
    if (pager) {
      pager.hidden = maxPages <= 1;
      pager.innerHTML = '';
      if (maxPages > 1) {
        const make = (label, page, disabled = false, active = false) => {
          const b = document.createElement('button');
          b.type = 'button'; b.textContent = label; b.disabled = disabled;
          if (active) b.classList.add('active');
          b.onclick = () => { catalogPage = page; drawPage(); document.getElementById('catalog')?.scrollIntoView({behavior:'smooth',block:'start'}); };
          pager.appendChild(b);
        };
        const dots = () => {
          const s = document.createElement('span');
          s.textContent = '…';
          s.style.cssText = 'color:var(--muted);padding:0 4px;font-weight:700';
          pager.appendChild(s);
        };
        make('‹', catalogPage - 1, catalogPage <= 1);
        const nums = new Set([1, maxPages, catalogPage - 1, catalogPage, catalogPage + 1].filter(n => n >= 1 && n <= maxPages));
        const sorted = Array.from(nums).sort((x, y) => x - y);
        let prev = 0;
        for (const n of sorted) {
          if (prev && n - prev > 1) dots();
          make(String(n), n, false, n === catalogPage);
          prev = n;
        }
        make('›', catalogPage + 1, catalogPage >= maxPages);
      }
    }
    };
    drawPage();
    fillMissingBackdrops();
  }

  function filterInitialItems() {
    let list = Array.isArray(window.__INITIAL_CATALOG__) ? window.__INITIAL_CATALOG__ : [];
    if (category) {
      list = list.filter(item => Array.isArray(item.category_slugs) && item.category_slugs.includes(category));
    }
    if (q) {
      const needle = q.toLowerCase();
      list = list.filter(item =>
        String(item.title || '').toLowerCase().includes(needle) ||
        String(item.overview || '').toLowerCase().includes(needle)
      );
    }
    return list;
  }

  if (Array.isArray(window.__INITIAL_CATALOG__)) {
    renderItems(filterInitialItems());
  }

  async function load() {
    try {
      const params = new URLSearchParams();
      if (q) params.set('q', q);
      if (category) params.set('category', category);
      const qs = params.toString();
      const r = await fetch('/api/catalog' + (qs ? '?' + qs : ''), { cache: 'no-store' });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) {
        if (Array.isArray(window.__INITIAL_CATALOG__)) {
          renderItems(filterInitialItems());
          return;
        }
        throw new Error(d.message || d.detail || ('Catalog API returned HTTP ' + r.status));
      }
      if (Array.isArray(d.items)) {
        if (!q && !category) window.__INITIAL_CATALOG__ = d.items;
        renderItems(d.items);
      } else {
        renderItems(filterInitialItems());
      }
    } catch (e) {
      if (Array.isArray(window.__INITIAL_CATALOG__)) {
        renderItems(filterInitialItems());
        return;
      }
      const message = (e && e.message) ? e.message : 'Catalog request failed';
      const grid = document.getElementById('catalog-grid');
      const safeMessage = String(message).replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',"'":'&#39;'}[c]));
      grid.innerHTML = '<div style="grid-column:1/-1;padding:38px 16px;text-align:center;background:#141414;border:1px solid #333;border-radius:14px"><strong style="display:block;font-size:17px;color:#fff;margin-bottom:8px">Catalog temporarily unavailable</strong><p class="muted" style="margin-bottom:14px">' + safeMessage + '</p><button class="btn-yellow" type="button" id="catalog-retry">Try again</button></div>';
      document.getElementById('catalog-retry')?.addEventListener('click', load);
      document.getElementById('result-count').textContent = 'Unavailable';
    }
  }
  await load();
})();
</script>`;
  return renderBaseLayout({ title: 'HITLER YT · Movies & Series', content });
}

function renderSearchHtml({ results, query, typeFilter, yearFilter, genreFilter, categoryFilter, categories, genres }) {
  const yearOptions = [];
  for (let y = 2026; y > 1990; y--) {
    yearOptions.push(`<option value="${y}" ${String(yearFilter) === String(y) ? 'selected' : ''}>${y}</option>`);
  }
  const genreSelect = genres.length
    ? `<select name="genre" class="chip" style="appearance:auto;cursor:pointer;padding:7px 12px" onchange="this.form.submit()">
        <option value="">All Genres</option>
        ${genres.map((g) => `<option value="${escapeHtml(g)}" ${genreFilter === g ? 'selected' : ''}>${escapeHtml(g)}</option>`).join('')}
      </select>`
    : '';
  const catSelect = categories.length
    ? `<select name="category" class="chip" style="appearance:auto;cursor:pointer;padding:7px 12px" onchange="this.form.submit()">
        <option value="">All Categories</option>
        ${categories.map((c) => `<option value="${escapeHtml(c.slug)}" ${categoryFilter === c.slug ? 'selected' : ''}>${escapeHtml(c.name)}</option>`).join('')}
      </select>`
    : '';

  const cardsHtml = results.length
    ? results
        .map((p) => {
          const imgUrl = p.backdrop_path
            ? (String(p.backdrop_path).startsWith('http') ? p.backdrop_path : `https://image.tmdb.org/t/p/w1280${p.backdrop_path}`)
            : pagePosterPath(p.poster_path);
          const year = p.release_date ? String(p.release_date).slice(0, 4) : '';
          const mediaType = p.media_type ? escapeHtml(String(p.media_type).toUpperCase()) : '';
          const metaLine = [year, mediaType].filter(Boolean).join(' · ');
          const genreBadge = Array.isArray(p.genres) && p.genres.length ? `<span class="badge badge-genre">${escapeHtml(String(p.genres[0]).toUpperCase())}</span>` : '';
          return `<a class="poster-card" href="/title/${encodeURIComponent(p.slug)}">
            <div class="card-media">
              <img src="${escapeHtml(imgUrl)}" alt="${escapeHtml(p.title)}" loading="lazy">
              <div class="play-hint"><span>▶</span></div>
            </div>
            <div class="info">
              <div class="title">${escapeHtml(p.title)}</div>
              <div class="meta">${metaLine}</div>
              ${genreBadge ? `<div class="badge-row">${genreBadge}</div>` : ''}
            </div>
          </a>`;
        })
        .join('')
    : `<p class="muted" style="grid-column:1/-1;padding:48px 0;text-align:center">
        No titles matching your filters were found.<br>
        <a href="/search" style="color:var(--yellow);margin-top:10px;display:inline-block">Clear all filters</a>
      </p>`;

  const content = `
<form class="search-bar" action="/search" method="get" style="margin:10px 0 6px">
  <i class="fa-solid fa-magnifying-glass" style="color:#6b7280;font-size:14px"></i>
  <input name="q" value="${escapeHtml(query)}" placeholder="Search here..." autocomplete="off" maxlength="100">
  <button type="submit">Search</button>
</form>

<form action="/search" method="get" class="filters" style="margin:14px 0 6px">
  ${query ? `<input type="hidden" name="q" value="${escapeHtml(query)}">` : ''}
  <div class="cat-nav" style="margin-bottom:10px">
    <select name="type" class="chip" style="appearance:auto;cursor:pointer;padding:7px 12px" onchange="this.form.submit()">
      <option value="">All Types</option>
      <option value="movie" ${typeFilter === 'movie' ? 'selected' : ''}>Movies</option>
      <option value="tv" ${typeFilter === 'tv' ? 'selected' : ''}>Web Series</option>
    </select>
    <select name="year" class="chip" style="appearance:auto;cursor:pointer;padding:7px 12px" onchange="this.form.submit()">
      <option value="">All Years</option>
      ${yearOptions.join('')}
    </select>
    ${genreSelect}
    ${catSelect}
    <button type="submit" class="btn-yellow" style="padding:7px 14px;font-size:12px">Apply</button>
    ${query || typeFilter || yearFilter || genreFilter || categoryFilter ? '<a href="/search" class="chip">Clear</a>' : ''}
  </div>
</form>

<div class="section-head" id="catalog">
  <h2>${query ? `Results for “${escapeHtml(query)}”` : 'Browse Library'}</h2>
  <span class="chip">${results.length} titles</span>
</div>

<div class="poster-grid">${cardsHtml}</div>`;

  return renderBaseLayout({
    title: `${query ? `Search: ${query}` : 'Search'} · HITLER YT`,
    content,
  });
}


function extractWatchShortCode(url) {
  if (!url || typeof url !== 'string') return null;
  const raw = url.trim();
  if (!raw) return null;
  let path = raw;
  try {
    if (raw.includes('://') || raw.startsWith('/')) {
      const u = new URL(raw.startsWith('/') ? `https://x.invalid${raw}` : raw);
      path = u.pathname || raw;
    }
  } catch (_) {
    path = raw;
  }
  const re = /(?:^|\/)watch\/([A-Za-z0-9_-]{3,64})(?:\/|$|\?|#)/i;
  let m = path.match(re);
  if (m) return m[1];
  m = raw.match(re);
  return m ? m[1] : null;
}

function filestoreDeepLink(username, shortCode) {
  const uname = String(username || '').trim().replace(/^@+/, '');
  const code = String(shortCode || '').trim();
  return `https://t.me/${uname}?start=file_${code}`;
}

/**
 * Mirror Watch-box groups only. Button URLs must be /watch/<code>.
 * Dedupes by short_code to avoid duplicate Telegram buttons/groups.
 */
function buildTelegramGroupsFromWatch(groups, filestoreUsername) {
  const uname = String(filestoreUsername || '').trim().replace(/^@+/, '');
  if (!uname || !Array.isArray(groups) || !groups.length) return [];
  const out = [];
  const seenGlobal = new Set();
  for (const g of groups) {
    if (!g || typeof g !== 'object') continue;
    const box = String(g.box || 'watch').trim().toLowerCase();
    if (box && box !== 'watch') continue;
    const buttonsOut = [];
    const seenInGroup = new Set();
    const buttons = Array.isArray(g.buttons) ? g.buttons : [];
    for (const b of buttons) {
      if (!b || typeof b !== 'object') continue;
      const bname = String(b.name || '').trim();
      const burl = String(b.url || '').trim();
      if (!bname || !burl) continue;
      const code = extractWatchShortCode(burl);
      if (!code) continue;
      if (seenInGroup.has(code) || seenGlobal.has(code)) continue;
      seenInGroup.add(code);
      seenGlobal.add(code);
      buttonsOut.push({ name: bname, url: filestoreDeepLink(uname, code) });
    }
    if (buttonsOut.length) {
      out.push({
        box: 'telegram',
        name: String(g.name || 'Watch').trim() || 'Watch',
        buttons: buttonsOut,
      });
    }
  }
  return out;
}

function renderTitleHtml(page, cloudflareUrl, filestoreUsername = "") {
  const headExtra = `<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin><link rel="dns-prefetch" href="https://cdn.jsdelivr.net"><style>
    .detail{display:grid;grid-template-columns:minmax(160px,280px) 1fr;gap:28px;align-items:start;margin-top:12px}
    .detail img{width:100%;border-radius:16px;border:1px solid var(--line);box-shadow:var(--shadow)}
    .detail h1{font-size:clamp(1.5rem,4vw,2.35rem);line-height:1.1;margin:0 0 12px}
    .meta{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
    .meta span{background:var(--bg-card);border:1px solid var(--line);padding:6px 12px;border-radius:999px;color:var(--muted);font-size:12px;font-weight:600}
    .eyebrow{color:var(--accent);font-weight:800;font-size:11px;letter-spacing:.14em;text-transform:uppercase;margin-bottom:8px;font-family:var(--font-display)}
    .tools{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
    .tools .btn-yellow{font-size:13px;padding:10px 16px;border-radius:999px}
    .link-box{background:linear-gradient(155deg,rgba(18,21,31,.98),rgba(10,12,18,.98));border:1px solid var(--line);border-radius:16px;padding:18px;margin-top:18px;box-shadow:0 12px 40px rgba(0,0,0,.25)}
    .link-box h2{font-size:1.05rem;margin:0 0 12px;display:flex;align-items:center;gap:10px}
    .link-box.watch h2{color:#7dd3fc}.link-box.download h2{color:#6ee7b7}.link-box.telegram h2{color:#5eead4}
    .link-box.telegram{border-color:rgba(61,214,198,.22);background:linear-gradient(155deg,#0c1924,#0a121c)}
    .link-box .box-hint{color:var(--muted);font-size:12px;margin:-4px 0 12px;line-height:1.4}
    .groups-list{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px;margin-top:8px}
    .groups-empty{grid-column:1/-1}
    .group-block{background:rgba(0,0,0,.25);border:1px solid var(--line);border-radius:12px;padding:14px;margin-top:0;display:flex;flex-direction:column;justify-content:space-between;transition:border-color .18s ease,background .18s ease}
    .group-block:hover{border-color:rgba(255,255,255,.22);background:rgba(255,255,255,.04)}
    .season-selector{display:flex;flex-wrap:wrap;gap:9px;margin:0 0 14px;padding:10px;border:1px solid rgba(255,255,255,.1);border-radius:16px;background:rgba(8,9,13,.75)}
    .season-selector button{border:1px solid rgba(255,255,255,.1);background:#171820;color:#c8c6d1;border-radius:999px;padding:9px 15px;font-weight:750;cursor:pointer}
    .season-selector button.active{background:linear-gradient(120deg,#e8d9ff,#d8b77e);color:#17151b;border:0}

    .group-block h3{font-size:14px;margin:0 0 10px;color:var(--text);font-weight:700}
    .tools a[href*="t.me/"]{background:linear-gradient(135deg,#0ea5e9,#2563eb)!important;color:#fff;border:0}
    .groups-pager{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
    .groups-pager .pg-btn{background:var(--bg-card);border:1px solid var(--line);color:var(--text);border-radius:8px;padding:8px 12px;font:600 13px var(--font);cursor:pointer}
    .groups-pager .pg-btn:disabled{opacity:.4;cursor:not-allowed}
    .groups-pager .pg-info{color:var(--muted);font-size:13px;min-width:90px;text-align:center}
    .groups-pager .pg-jump{display:flex;align-items:center;gap:6px;margin-left:auto}
    .groups-pager .pg-jump label{color:var(--muted);font-size:12px}
    .groups-pager .pg-jump input{width:64px;background:var(--bg);border:1px solid var(--line);color:#fff;border-radius:8px;padding:8px 10px;font:600 13px var(--font);text-align:center}
    .groups-pager .pg-jump button{background:var(--accent);border:0;color:#0b0c10;border-radius:8px;padding:8px 12px;font:700 13px var(--font);cursor:pointer}
    .auto-open-banner{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:14px 16px;margin:12px 0 0;border-radius:14px;background:linear-gradient(135deg,rgba(139,92,246,.12),rgba(37,99,235,.1));border:1px solid rgba(139,92,246,.28);color:var(--text)}
    .auto-open-banner .spinner{width:22px;height:22px;border-radius:50%;border:2px solid rgba(255,255,255,.2);border-top-color:#8b5cf6;animation:title-spin .7s linear infinite}
    @keyframes title-spin{to{transform:rotate(360deg)}}
    .auto-open-banner a{color:#22d3ee;font-weight:700}
    @media(max-width:650px){.detail{grid-template-columns:1fr}.detail img{max-width:220px}.groups-pager .pg-jump{margin-left:0;width:100%}}

    /* Bottom-left floating notification opt-in button (hidden once granted or in fullscreen) */
    .notify-fab{
      position:fixed;left:16px;bottom:18px;z-index:190;
      display:inline-flex;align-items:center;gap:8px;
      padding:10px 15px;border-radius:999px;
      background:linear-gradient(125deg,rgba(15,23,42,.95),rgba(30,41,59,.96));
      border:1px solid rgba(139,92,246,.55);color:#f8fafc;
      font-size:12.5px;font-weight:800;letter-spacing:.02em;cursor:pointer;
      box-shadow:0 12px 30px rgba(0,0,0,.55),0 0 18px rgba(139,92,246,.22);
      
      transition:transform .16s ease,border-color .16s ease,opacity .2s ease;
      touch-action:manipulation;
    }
    .notify-fab:hover{transform:translateY(-2px);border-color:rgba(34,211,238,.75)}
    .notify-fab[hidden]{display:none!important}
    @media(max-width:600px){.notify-fab{left:12px;bottom:14px;padding:9px 13px;font-size:12px}}

  </style>`;

  const poster = pagePosterPath(page.poster_path);
  const allGroups = Array.isArray(page.groups) ? page.groups : [];
  const boxes = [
    ['watch', 'Watch', '▶'],
    ['download', 'Download', '⬇'],
  ];

  const boxesHtml = boxes
    .map(([boxKey, boxTitle, boxIcon]) => {
      const boxGroups = allGroups.filter((g) => (g?.box || 'watch') === boxKey);
      let groupsContent;
      if (!boxGroups.length) {
        groupsContent = `<p class="muted groups-empty" style="margin:0;font-size:13px">No ${escapeHtml(boxTitle.toLowerCase())} links added yet.</p>`;
      } else {
        groupsContent = boxGroups
          .map((group, idx) => {
            const buttons = Array.isArray(group.buttons) ? group.buttons : [];
            const btnsHtml = buttons
              .map(
                (btn, bi) =>
                  `<a class="btn-yellow cf-media-btn${boxKey === 'watch' ? ' watch-btn' : ''}" href="${escapeHtml(btn.url || '#')}" data-raw-url="${escapeHtml(btn.url || '#')}" data-group-index="${idx}" data-button-index="${bi}" rel="noopener"${boxKey === 'watch' ? '' : ' target="_blank"'}>${escapeHtml(btn.name || 'Link')}</a>`,
              )
              .join('');
            return `<div class="group-block" data-group-index="${idx}" data-group-name="${escapeHtml(group.name || '')}">
                <h3>${escapeHtml(group.name || '')}</h3>
                <div class="tools">${btnsHtml}</div>
              </div>`;
          })
          .join('');
      }
      const pagerHtml =
        boxGroups.length > 5
          ? `<div class="groups-pager" data-box="${boxKey}" data-total="${boxGroups.length}" data-per-page="5">
        <button type="button" class="pg-btn pg-prev" aria-label="Previous page">← Prev</button>
        <span class="pg-info">Page <span class="pg-cur">1</span> / <span class="pg-max">1</span></span>
        <button type="button" class="pg-btn pg-next" aria-label="Next page">Next →</button>
        <div class="pg-jump">
          <label for="pg-jump-${boxKey}">Go to</label>
          <input id="pg-jump-${boxKey}" class="pg-input" type="number" min="1" inputmode="numeric" placeholder="#">
          <button type="button" class="pg-go">Go</button>
        </div>
      </div>`
          : '';

      return `<section class="link-box ${boxKey}" aria-label="${escapeHtml(boxTitle)} links" data-box="${boxKey}">
        <h2><span aria-hidden="true">${boxIcon}</span>${escapeHtml(boxTitle)}</h2>
        ${boxKey === 'watch' ? '<div class="season-selector" id="seasonSelector" hidden aria-label="Available seasons"></div>' : ''}
        <div class="groups-list" data-box="${boxKey}">${groupsContent}</div>
        ${pagerHtml}
      </section>`;
    })
    .join('');

  const tgGroups = buildTelegramGroupsFromWatch(allGroups, filestoreUsername);
  let telegramHtml = '';
  if (tgGroups.length) {
    const tgContent = tgGroups.map((group, idx) => {
      const buttons = Array.isArray(group.buttons) ? group.buttons : [];
      const btnsHtml = buttons.map((btn) =>
        `<a class="btn-yellow" href="${escapeHtml(btn.url || '#')}" rel="noopener" target="_blank">${escapeHtml(btn.name || 'Link')}</a>`
      ).join('');
      return `<div class="group-block" data-group-index="${idx}">
          <h3>${escapeHtml(group.name || '')}</h3>
          <div class="tools">${btnsHtml}</div>
        </div>`;
    }).join('');
    const tgPager = tgGroups.length > 5
      ? `<div class="groups-pager" data-box="telegram" data-total="${tgGroups.length}" data-per-page="5">
        <button type="button" class="pg-btn pg-prev" aria-label="Previous page">← Prev</button>
        <span class="pg-info">Page <span class="pg-cur">1</span> / <span class="pg-max">1</span></span>
        <button type="button" class="pg-btn pg-next" aria-label="Next page">Next →</button>
        <div class="pg-jump">
          <label for="pg-jump-telegram">Go to</label>
          <input id="pg-jump-telegram" class="pg-input" type="number" min="1" inputmode="numeric" placeholder="#">
          <button type="button" class="pg-go">Go</button>
        </div>
      </div>`
      : '';
    telegramHtml = `<section class="link-box telegram" aria-label="Telegram links" data-box="telegram">
        <h2><span aria-hidden="true">✈</span>Get in Telegram</h2>
        <p class="box-hint">Get file in Telegram</p>
        <div class="groups-list" data-box="telegram">${tgContent}</div>
        ${tgPager}
      </section>`;
  }

  const watchBoxGroups = allGroups.filter((g) => (g?.box || 'watch') === 'watch');
  const hasFirstWatch = watchBoxGroups.some((g) => Array.isArray(g.buttons) && g.buttons[0] && g.buttons[0].url);
  const autoBanner = hasFirstWatch
    ? `<div class="auto-open-banner" id="autoOpenBanner">
      <div class="spinner" aria-hidden="true"></div>
      <div>
        <strong>Opening built-in player…</strong>
        <div class="muted" style="font-size:12px;margin-top:2px">First Watch group · first quality</div>
      </div>
      <a href="#" id="manualWatchLink">Open manually</a>
    </div>`
    : '';

  const genresHtml =
    Array.isArray(page.genres) && page.genres.length
      ? `<div class="meta">${page.genres.map((g) => `<span>${escapeHtml(g)}</span>`).join('')}</div>`
      : '';

  const content = `
<article class="detail">
  <img src="${escapeHtml(poster)}" alt="${escapeHtml(page.title)} poster">
  <div>
    <div class="eyebrow">HITLER YT · ${escapeHtml(String(page.media_type || 'movie').toUpperCase())}</div>
    <h1>${escapeHtml(page.title)}</h1>
    <div class="meta">
      <span>${escapeHtml(page.release_date || 'Release date unavailable')}</span>
      <span>★ ${escapeHtml(page.rating ?? 'N/A')}</span>
    </div>
    <p class="muted" style="margin:10px 0 14px;line-height:1.5">${escapeHtml(page.overview || '')}</p>
    ${genresHtml}
    ${page.imdb_id ? `<p class="muted" style="margin-top:8px">IMDb: ${escapeHtml(page.imdb_id)}</p>` : ''}
    ${page.tagline ? `<p style="margin-top:8px"><em>${escapeHtml(page.tagline)}</em></p>` : ''}
    ${autoBanner}
    ${boxesHtml}
    ${telegramHtml}
  </div>
</article>
<script>
(function(){
  const TITLE_SLUG = ${safeJsonForScript(page.slug || '')};
  function extractWatchCode(url) {
    if (!url) return null;
    try {
      const m = String(url).match(/(?:^|\\/)watch\\/([A-Za-z0-9_-]{3,64})(?:\\/|$|\\?|#)/i);
      return m ? m[1] : null;
    } catch (_) { return null; }
  }
  function buildWatchHref(rawUrl, groupIndex, buttonIndex) {
    const code = extractWatchCode(rawUrl);
    if (!code) return rawUrl;
    const params = new URLSearchParams();
    if (TITLE_SLUG) params.set('title', TITLE_SLUG);
    params.set('g', String(groupIndex || 0));
    params.set('b', String(buttonIndex || 0));
    return '/watch/' + code + '?' + params.toString();
  }
  document.querySelectorAll('a.watch-btn').forEach(a => {
    const raw = a.getAttribute('data-raw-url') || a.getAttribute('href') || '';
    const gi = parseInt(a.getAttribute('data-group-index') || '0', 10) || 0;
    const bi = parseInt(a.getAttribute('data-button-index') || '0', 10) || 0;
    const href = buildWatchHref(raw, gi, bi);
    a.setAttribute('href', href);
    a.removeAttribute('target');
  });
  (async () => {
    let cfBase = ${safeJsonForScript(cloudflareUrl || '')};
    function rewriteToCloudflare(rawHref, baseOrigin) {
      if (!rawHref || !baseOrigin) return rawHref;
      const cleanBase = String(baseOrigin).trim().replace(/\\/+$/, '');
      if (!cleanBase.startsWith('http://') && !cleanBase.startsWith('https://')) return rawHref;
      if (rawHref.startsWith('/')) return cleanBase + rawHref;
      try {
        const u = new URL(rawHref, window.location.origin);
        const cf = new URL(cleanBase);
        if (u.protocol === 'http:' || u.protocol === 'https:') {
          u.protocol = cf.protocol;
          u.host = cf.host;
          return u.toString();
        }
      } catch (_) {}
      return rawHref;
    }
    function applyCloudflareButtons(baseOrigin) {
      if (!baseOrigin) return;
      document.querySelectorAll('a.cf-media-btn:not(.watch-btn)').forEach(a => {
        const raw = a.getAttribute('data-raw-url') || a.getAttribute('href') || '';
        const updated = rewriteToCloudflare(raw, baseOrigin);
        if (updated) a.setAttribute('href', updated);
      });
    }
    if (cfBase) applyCloudflareButtons(cfBase);
    try {
      const r = await fetch('/api/site-settings', { cache: 'no-store' });
      if (r.ok) {
        const s = await r.json();
        const latestCf = s.cloudflare_url || s.backend_url || cfBase;
        if (latestCf) applyCloudflareButtons(latestCf);
      }
    } catch (_) {}
  })();
  const firstBtn = document.querySelector('a.watch-btn[data-group-index="0"][data-button-index="0"]')
    || document.querySelector('a.watch-btn');
  if (firstBtn) {
    const dest = firstBtn.getAttribute('href');
    const manual = document.getElementById('manualWatchLink');
    if (manual) manual.setAttribute('href', dest);
    const params = new URLSearchParams(window.location.search);
    const skip = params.get('stay') === '1' || params.get('noredir') === '1';
    // Light-speed: only auto-open when a single watch group exists; multi-group stays interactive
    // Always open first watch group / first button instantly.
    // All groups remain selectable in the /watch/ side panel.
    if (!skip && dest) {
      window.location.replace(dest);
    } else {
      const banner = document.getElementById('autoOpenBanner');
      if (banner) banner.style.display = 'none';
    }
  }
  
  // Seasons from group names (S01E01 etc). Only real seasons. EXTRA for non-S/E groups.
  (function setupSeasonNavigation(){
    var list=document.querySelector('.groups-list[data-box="watch"]');
    var selector=document.getElementById('seasonSelector');
    if(!list||!selector) return;
    var blocks=Array.prototype.slice.call(list.querySelectorAll('.group-block'));
    if(blocks.length<=1) return;
    var parsed=[], nonEpisode=[];
    function parseEpisode(name) {
      const text = String(name || '').replace(/[._]+/g, ' ').trim();
      // NO backslash escapes — survives template-literal embedding on Vercel
      let m = text.match(/S([0-9]{1,3})[ ]*E([0-9]{1,4})/i);
      if (m) return { season: Number(m[1]), episode: Number(m[2]) };
      m = text.match(/([0-9]{1,3})[ ]*[xX][ ]*([0-9]{1,4})/);
      if (m) return { season: Number(m[1]), episode: Number(m[2]) };
      m = text.match(/Season[ ]*([0-9]{1,3})[ ]*(?:Episode|Ep)[ ]*([0-9]{1,4})/i);
      if (m) return { season: Number(m[1]), episode: Number(m[2]) };
      m = text.match(/S([0-9]{1,3})[ ._-]+(?:Episode|Ep)[ ]*([0-9]{1,4})/i);
      if (m) return { season: Number(m[1]), episode: Number(m[2]) };
      m = text.match(/(?:Episode|Ep)[ ]*([0-9]{1,4})/i);
      if (m) return { season: 1, episode: Number(m[1]) };
      // glued forms already covered by S01E01 first pattern
      return null;
    }
    blocks.forEach(function(block){
      var name=block.getAttribute('data-group-name')||(block.querySelector('h3')&&block.querySelector('h3').textContent)||'';
      var ep=parseEpisode(name);
      if(ep && Number.isFinite(ep.season) && Number.isFinite(ep.episode)){
        block.dataset.season=String(ep.season);block.dataset.episode=String(ep.episode);
        parsed.push({block:block,season:ep.season,episode:ep.episode,name:name});
      } else nonEpisode.push(block);
    });
    var watchPager=document.querySelector('.groups-pager[data-box="watch"]');
    if(parsed.length){
      parsed.sort(function(a,b){return a.season-b.season||a.episode-b.episode;});
      var merged=[];
      parsed.forEach(function(item){
        var key=item.season+'-'+item.episode,existing=merged.find(function(x){return x.key===key;});
        if(!existing){merged.push({key:key,season:item.season,episode:item.episode,block:item.block});return;}
        var target=existing.block.querySelector('.tools'),source=item.block.querySelector('.tools');
        if(target&&source){ Array.prototype.slice.call(source.querySelectorAll('a')).forEach(function(a){ target.appendChild(a.cloneNode(true)); }); }
        item.block.style.display='none';
      });
      selector.hidden=false;
      if(watchPager) watchPager.style.display='none';
      var seasons=Array.from(new Set(merged.map(function(x){return x.season;}))).sort(function(a,b){return a-b;});
      var selected=seasons[0];
      seasons.forEach(function(season){
        var count=merged.filter(function(x){return x.season===season;}).length;
        var b=document.createElement('button'); b.type='button'; b.dataset.season=String(season);
        b.textContent='Season '+season+' ('+count+' episodes)';
        b.addEventListener('click',function(){selected=season;render();});
        selector.appendChild(b);
      });
      function render(){
        selector.querySelectorAll('button').forEach(function(b){b.classList.toggle('active',Number(b.dataset.season)===selected);});
        nonEpisode.forEach(function(b){b.style.display='none';});
        merged.forEach(function(x){x.block.style.display=x.season===selected?'':'none'; list.appendChild(x.block);});
      }
      render();
      // EXTRA section for non-episode groups
      if(nonEpisode.length){
        var extra=document.createElement('div'); extra.className='extra-groups'; extra.style.marginTop='16px';
        var h=document.createElement('h3'); h.textContent='EXTRA / Other groups'; h.style.fontSize='14px'; h.style.marginBottom='8px';
        extra.appendChild(h);
        nonEpisode.forEach(function(b){ b.style.display=''; extra.appendChild(b); });
        list.parentNode.appendChild(extra);
      }
      return;
    }
    // No S/E labels: group picker
    if(nonEpisode.length>1){
      selector.hidden=false; selector.setAttribute('aria-label','Available groups');
      if(watchPager) watchPager.style.display='none';
      var selected=0;
      nonEpisode.forEach(function(block,i){
        var b=document.createElement('button'); b.type='button'; b.dataset.group=String(i);
        b.textContent=((block.querySelector('h3')&&block.querySelector('h3').textContent)||('Group '+(i+1))).trim();
        b.addEventListener('click',function(){selected=i;render();});
        selector.appendChild(b);
      });
      function render(){
        selector.querySelectorAll('button').forEach(function(b){b.classList.toggle('active',Number(b.dataset.group)===selected);});
        nonEpisode.forEach(function(b,i){b.style.display=i===selected?'':'none';});
      }
      render();
    }
  })();

  var PER=5;
  function setupBox(boxKey){
    var list=document.querySelector('.groups-list[data-box="'+boxKey+'"]');
    var pager=document.querySelector('.groups-pager[data-box="'+boxKey+'"]');
    if(!list) return;
    var blocks=Array.prototype.slice.call(list.querySelectorAll('.group-block'));
    if(blocks.length<=PER){ if(pager) pager.style.display='none'; return; }
    if(pager) pager.style.display='flex';
    var page=1;
    var max=Math.max(1,Math.ceil(blocks.length/PER));
    var curEl=pager&&pager.querySelector('.pg-cur');
    var maxEl=pager&&pager.querySelector('.pg-max');
    var prevBtn=pager&&pager.querySelector('.pg-prev');
    var nextBtn=pager&&pager.querySelector('.pg-next');
    var input=pager&&pager.querySelector('.pg-input');
    var goBtn=pager&&pager.querySelector('.pg-go');
    if(maxEl) maxEl.textContent=String(max);
    if(input){ input.max=String(max); input.min='1'; }
    function render(){
      page=Math.min(Math.max(1,page),max);
      var start=(page-1)*PER, end=start+PER;
      blocks.forEach(function(el,i){ el.style.display=(i>=start&&i<end)?'':'none'; });
      if(curEl) curEl.textContent=String(page);
      if(prevBtn) prevBtn.disabled=page<=1;
      if(nextBtn) nextBtn.disabled=page>=max;
      if(input) input.value='';
    }
    function goTo(n){
      var num=parseInt(n,10);
      if(!isFinite(num)||num<1) return;
      page=num; render();
    }
    if(prevBtn) prevBtn.addEventListener('click',function(){ page-=1; render(); });
    if(nextBtn) nextBtn.addEventListener('click',function(){ page+=1; render(); });
    if(goBtn&&input){
      goBtn.addEventListener('click',function(){ goTo(input.value); });
      input.addEventListener('keydown',function(e){ if(e.key==='Enter'){ e.preventDefault(); goTo(input.value); } });
      input.addEventListener('change',function(){ goTo(input.value); });
    }
    render();
  }
  setupBox('watch');
  setupBox('download');
  setupBox('telegram');
})();
</script>`;

  return renderBaseLayout({
    title: `${page.title || 'Title'} · HITLER YT`,
    headExtra,
    content,
  });
}

function renderPanelHtml(settings) {
  const headExtra = `<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin><link rel="dns-prefetch" href="https://cdn.jsdelivr.net"><style>
    .admin-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:14px}
    .admin-card{padding:18px}
    .switch{display:flex;justify-content:space-between;align-items:center;padding:12px 0;border-bottom:1px solid #1e3d64}
    .switch input{accent-color:#8b5cf6;width:20px;height:20px}
    .admin-card input,.admin-card select{width:100%;padding:11px;background:#091a31;border:1px solid #28558b;color:white;border-radius:10px;margin:6px 0}
    .result{padding:12px;border:1px solid #244c7c;border-radius:10px;margin:10px 0;background:#071426}
    #tmdb-results .result,#categories .result{cursor:pointer}
    #tmdb-results .result:hover{background:#10294a}
    #page-search{font-weight:700}
    .admin-card h2,.admin-card h3{font-weight:900;letter-spacing:.2px}
    .admin-card button{font-weight:800}
    .box-panel{border:1px solid #244c7c;border-radius:14px;padding:16px;background:#061120}
    .box-panel.watch-panel{border-color:#2563eb}
    .box-panel.download-panel{border-color:#10b981}
    .group-card{border:1px solid #2b5485;border-radius:12px;padding:12px;margin:12px 0;background:#0b1c33}
    .group-actions{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
    .btn-row{border:1px solid #1e3a5f;border-radius:10px;padding:10px;margin-top:8px;background:#071324}
    .field-label{display:block;font-size:12px;font-weight:700;color:#93c5fd;margin-top:6px}
    @media(max-width:600px){
      .admin-card{padding:13px}
      .admin-grid{grid-template-columns:1fr}
      .admin-card input,.admin-card select,.admin-card button{min-height:44px}
    }
  </style>`;

  const switches = [
    ['downloads_enabled', 'Downloads'],
    ['streaming_enabled', 'Streaming'],
    ['built_in_player_enabled', 'Built-in player'],
    ['auto_player_redirect', 'Automatic player redirect'],
  ]
    .map(
      ([key, label]) =>
        `<label class="switch">${escapeHtml(label)}<input type="checkbox" data-key="${key}" ${settings[key] ? 'checked' : ''}></label>`,
    )
    .join('');

  const content = `<h1>HITLER YT · Control Center</h1>
<p class="muted">Manage website and playback settings. Changes are saved to MongoDB.</p>

<div class="admin-grid">
  <section class="card admin-card">
    <h2>Bot & Player</h2>
    <div id="switches">${switches}</div>
    <label class="field-label">Access permissions</label>
    <select id="access_mode">
      <option value="all" ${settings.access_mode === 'all' ? 'selected' : ''}>All users</option>
      <option value="admins" ${settings.access_mode === 'admins' ? 'selected' : ''}>Admins only</option>
      <option value="owners" ${settings.access_mode === 'owners' ? 'selected' : ''}>Owners only</option>
    </select>
    <p id="save-status" class="muted">Changes save automatically.</p>
  </section>

  <section class="card admin-card">
    <h2>🌐 Website & ngrok Tunnel URLs</h2>
    <label class="field-label">ngrok URL (Download, Stream & Button Links)</label>
    <input id="base-url" type="url" placeholder="https://your-ngrok-domain.ngrok-free.app">
    <label class="field-label">Backend Tunnel URL (ngrok → VPS)</label>
    <input id="backend-url" type="url" placeholder="https://your-ngrok-domain.ngrok-free.app">
    <label class="field-label">Vercel Website URL (Catalog Website)</label>
    <input id="vercel-url" type="url" readonly placeholder="Detected on first Vercel visit">
    <small class="muted" id="website-urls"></small>
    <button class="btn accent" type="button" onclick="saveUrls()" style="margin-top:8px;width:100%">Save & Rewrite Button URLs</button>
    <p id="url-status" class="muted" style="margin-top:6px">All download links, stream links, and title-page button URLs automatically use your ngrok URL.</p>
  </section>

  <section class="card admin-card">
    <h2>TMDB title search</h2>
    <input id="tmdb-q" placeholder="Search movie or series">
    <button class="btn accent" type="button" onclick="searchTMDB()" style="width:100%">Search TMDB</button>
    <div id="tmdb-results"></div>
  </section>

  <section class="card admin-card">
    <h2>Categories</h2>
    <input id="cat-name" placeholder="New category name">
    <button class="btn accent" type="button" onclick="addCategory()" style="width:100%">Create category</button>
    <div id="categories"></div>
  </section>
</div>

<section class="card admin-card" style="margin-top:16px">
  <h2>Page editor · groups & buttons</h2>
  <p class="muted">Select a page below, then add or edit unlimited groups and buttons in the <strong>Watch box</strong> and <strong>Download box</strong>. Every group name and button can be freely edited.</p>

  <input id="page-search" placeholder="Search by page name or paste /title/page-link" oninput="searchPages()">
  <select id="page-select" onchange="loadPageEditor()"><option value="">Choose a page…</option></select>
  <button class="btn" type="button" onclick="openPastedPage()">Open pasted page link</button>

  <div class="admin-grid" style="margin-top:10px">
    <div>
      <label class="field-label">Title</label>
      <input id="edit-title" placeholder="Title">
      <label class="field-label">Description</label>
      <input id="edit-overview" placeholder="Description">
      <label class="field-label">Poster URL or TMDB poster path</label>
      <input id="edit-poster" placeholder="Poster URL or TMDB poster path">
    </div>
    <div>
      <label class="field-label">Release Date</label>
      <input id="edit-date" placeholder="Release date (YYYY-MM-DD)">
      <label class="field-label">Rating</label>
      <input id="edit-rating" placeholder="Rating (e.g. 8.5)">
      <label class="field-label">Type</label>
      <select id="edit-type"><option value="movie">Movie</option><option value="tv">Web Series</option></select>
      <label class="field-label">Categories (comma-separated slugs)</label>
      <input id="edit-cats" placeholder="movies,web-series">
    </div>
  </div>

  <div class="admin-grid" style="margin:16px 0;align-items:start">
    <section class="box-panel watch-panel">
      <h3 style="color:#22d3ee">▶ WATCH BOX GROUPS</h3>
      <p class="muted" style="font-size:12px;margin:4px 0 8px">Add groups to the Watch box (e.g. Watch 1080p, Episode 1–10, Hindi Dub).</p>
      <label class="field-label">New Watch Group Name</label>
      <input id="new-watch-group-name" placeholder="Enter Watch group name (e.g. Watch Online 1080p)">
      <div class="group-actions">
        <button class="btn accent" type="button" onclick="addGroup('watch')">＋ Add Watch Group</button>
        <button class="btn" type="button" onclick="emptyBox('watch')">Empty Watch Box</button>
      </div>
      <div id="watch-groups-container" style="margin-top:12px"></div>
    </section>

    <section class="box-panel download-panel">
      <h3 style="color:#34d399">⬇ DOWNLOAD BOX GROUPS</h3>
      <p class="muted" style="font-size:12px;margin:4px 0 8px">Add groups to the Download box (e.g. Download 1080p, 720p, 480p).</p>
      <label class="field-label">New Download Group Name</label>
      <input id="new-download-group-name" placeholder="Enter Download group name (e.g. Direct Download 1080p)">
      <div class="group-actions">
        <button class="btn accent" type="button" onclick="addGroup('download')">＋ Add Download Group</button>
        <button class="btn" type="button" onclick="emptyBox('download')">Empty Download Box</button>
      </div>
      <div id="download-groups-container" style="margin-top:12px"></div>
    </section>
  </div>

  <div class="group-actions" style="margin-top:12px">
    <button class="btn accent" type="button" onclick="savePageEditor()">💾 Save Page Changes</button>
    <button class="btn" type="button" onclick="deleteCurrentPage()">🗑️ Delete Page</button>
  </div>
  <p id="edit-status" class="muted" style="margin-top:8px;font-weight:700"></p>
</section>

<script>
async function api(url, opts = {}) {
  const r = await fetch(url, {
    ...opts,
    headers: { 'Content-Type': 'application/json', ...(opts.headers || {}) },
  });
  if (!r.ok) {
    const payload = await r.json().catch(() => ({}));
    let errText = payload.detail || payload.message || payload.error || r.statusText || ('HTTP ' + r.status);
    if (Array.isArray(errText)) {
      errText = errText.map(e => (e && (e.msg || e.message)) ? e.msg || e.message : JSON.stringify(e)).join('; ');
    } else if (typeof errText === 'object') {
      errText = JSON.stringify(errText);
    }
    throw new Error(String(errText));
  }
  return r.json();
}

const status = document.getElementById('save-status');

async function loadUrls() {
  try {
    const d = await api('/api/admin/settings');
    document.getElementById('base-url').value = d.cloudflare_url || d.base_url || '';
    document.getElementById('backend-url').value = d.backend_url || d.cloudflare_url || '';
    document.getElementById('vercel-url').value = d.vercel_url || '';
    document.getElementById('website-urls').textContent =
      'Registered Vercel Website URLs: ' + ((d.website_urls || []).join(' · ') || 'Waiting for first Vercel visit');
  } catch (e) {
    document.getElementById('url-status').textContent = e.message;
  }
}

async function saveUrls() {
  const box = document.getElementById('url-status');
  try {
    const baseVal = document.getElementById('base-url').value.trim();
    const backVal = document.getElementById('backend-url').value.trim() || baseVal;
    const d = await api('/api/admin/settings', {
      method: 'PUT',
      body: JSON.stringify({ base_url: baseVal, backend_url: backVal, cloudflare_url: backVal || baseVal }),
    });
    document.getElementById('base-url').value = d.cloudflare_url || d.base_url || '';
    document.getElementById('backend-url').value = d.backend_url || d.cloudflare_url || '';
    document.getElementById('vercel-url').value = d.vercel_url || '';
    document.getElementById('website-urls').textContent =
      'Registered Vercel Website URLs: ' + ((d.website_urls || []).join(' · ') || 'Waiting for first Vercel visit');
    box.textContent = 'Saved to MongoDB! Download links, stream links, and title-page button URLs now use this ngrok URL.';
    if (document.getElementById('page-select').value) {
      await loadPageEditor();
    }
  } catch (e) {
    box.textContent = e.message;
  }
}

async function saveSettings() {
  const data = { access_mode: document.getElementById('access_mode').value };
  document.querySelectorAll('[data-key]').forEach(x => (data[x.dataset.key] = x.checked));
  try {
    await api('/api/admin/settings', { method: 'PUT', body: JSON.stringify(data) });
    status.textContent = 'Saved successfully.';
  } catch (e) {
    status.textContent = e.message;
  }
}

document.querySelectorAll('[data-key],#access_mode').forEach(x => x.addEventListener('change', saveSettings));

async function searchTMDB() {
  const q = document.getElementById('tmdb-q').value.trim();
  if (!q) return;
  const d = await api('/api/admin/tmdb-search?q=' + encodeURIComponent(q));
  const box = document.getElementById('tmdb-results');
  box.innerHTML = '';
  d.items.forEach(x => {
    const b = document.createElement('div');
    b.className = 'result';
    b.textContent = x.title + ' · ' + (x.release_date || '');
    b.onclick = () => createPage(x);
    box.append(b);
  });
}

async function createPage(x) {
  const defaultCat = x.media_type === 'tv' ? 'web-series' : 'movies';
  const created = await api('/api/admin/pages', {
    method: 'POST',
    body: JSON.stringify({
      title: x.title,
      overview: x.overview,
      poster_path: x.poster_path || '',
      backdrop_path: x.backdrop_path || '',
      release_date: x.release_date,
      rating: x.rating,
      media_type: x.media_type,
      tmdb_id: x.id,
      category_ids: [defaultCat],
      groups: [],
    }),
  });
  await loadPageList();
  if (created && created.slug) {
    document.getElementById('page-select').value = created.slug;
    await loadPageEditor();
  }
  alert('Page created and loaded in the editor below!');
}

async function loadPageList() {
  await searchPages();
  const requested = new URLSearchParams(location.search).get('page');
  if (requested) {
    const sel = document.getElementById('page-select');
    if ([...sel.options].some(o => o.value === requested)) {
      sel.value = requested;
      await loadPageEditor();
    }
  }
}

let pageSearchTimer;
async function searchPages() {
  clearTimeout(pageSearchTimer);
  return new Promise(resolve => {
    pageSearchTimer = setTimeout(async () => {
      try {
        let q = document.getElementById('page-search').value.trim();
        const match = q.match(/\\/title\\/([a-z0-9-]+)/i);
        if (match) q = match[1];
        const d = await api('/api/admin/pages' + (q ? '?q=' + encodeURIComponent(q) : ''));
        const sel = document.getElementById('page-select');
        const current = sel.value;
        sel.innerHTML = '<option value="">Choose a page…</option>';
        d.items.forEach(p => {
          const o = document.createElement('option');
          o.value = p.slug;
          o.textContent = p.title + ' · ' + p.slug;
          sel.append(o);
        });
        if (current && [...sel.options].some(o => o.value === current)) sel.value = current;
        if (match && d.items.length === 1) {
          sel.value = d.items[0].slug;
          await loadPageEditor();
        }
      } catch (e) {
        document.getElementById('edit-status').textContent = e.message;
      } finally {
        resolve();
      }
    }, 180);
  });
}

async function openPastedPage() {
  const raw = document.getElementById('page-search').value.trim();
  const match = raw.match(/\\/title\\/([a-z0-9-]+)/i);
  const slug = match ? match[1] : raw;
  const sel = document.getElementById('page-select');
  if ([...sel.options].some(o => o.value === slug)) {
    sel.value = slug;
    await loadPageEditor();
    return;
  }
  try {
    const p = await api('/api/admin/pages/' + encodeURIComponent(slug));
    await searchPages();
    sel.value = p.slug;
    await loadPageEditor();
  } catch (e) {
    document.getElementById('edit-status').textContent = 'Page not found. Search by its title or paste its /title/ link.';
  }
}

let currentGroups = [];

async function loadPageEditor() {
  const slug = document.getElementById('page-select').value;
  if (!slug) return;
  const p = await api('/api/admin/pages/' + encodeURIComponent(slug));
  document.getElementById('edit-title').value = p.title || '';
  document.getElementById('edit-overview').value = p.overview || '';
  document.getElementById('edit-poster').value = p.poster_path || '';
  document.getElementById('edit-date').value = p.release_date || '';
  document.getElementById('edit-rating').value = p.rating ?? '';
  document.getElementById('edit-type').value = p.media_type || 'movie';
  document.getElementById('edit-cats').value = (p.category_slugs || []).join(',');
  currentGroups = (p.groups || []).map(g => ({
    box: g.box === 'download' ? 'download' : 'watch',
    name: g.name || '',
    buttons: Array.isArray(g.buttons) ? g.buttons.map(b => ({ name: b.name || '', url: b.url || '' })) : [],
  }));
  renderGroups();
}

function moveGroupWithinBox(globalIdx, direction) {
  const targetBox = currentGroups[globalIdx]?.box || 'watch';
  const sameBoxIndices = [];
  currentGroups.forEach((g, idx) => {
    if ((g.box || 'watch') === targetBox) sameBoxIndices.push(idx);
  });
  const pos = sameBoxIndices.indexOf(globalIdx);
  const swapPos = pos + direction;
  if (pos === -1 || swapPos < 0 || swapPos >= sameBoxIndices.length) return;
  const otherGlobalIdx = sameBoxIndices[swapPos];
  const tmp = currentGroups[globalIdx];
  currentGroups[globalIdx] = currentGroups[otherGlobalIdx];
  currentGroups[otherGlobalIdx] = tmp;
  renderGroups();
}

function renderGroups() {
  const watchHost = document.getElementById('watch-groups-container');
  const downloadHost = document.getElementById('download-groups-container');
  watchHost.innerHTML = '';
  downloadHost.innerHTML = '';

  const watchIndices = [];
  const downloadIndices = [];
  currentGroups.forEach((g, idx) => {
    if ((g.box || 'watch') === 'download') downloadIndices.push(idx);
    else watchIndices.push(idx);
  });

  if (!watchIndices.length) {
    watchHost.innerHTML = '<p class="muted" style="font-size:12px">No Watch groups yet. Enter a name above and click "＋ Add Watch Group".</p>';
  }
  if (!downloadIndices.length) {
    downloadHost.innerHTML = '<p class="muted" style="font-size:12px">No Download groups yet. Enter a name above and click "＋ Add Download Group".</p>';
  }

  currentGroups.forEach((g, gi) => {
    const boxType = (g.box || 'watch') === 'download' ? 'download' : 'watch';
    g.box = boxType;
    const host = boxType === 'download' ? downloadHost : watchHost;
    const boxList = boxType === 'download' ? downloadIndices : watchIndices;
    const posInBox = boxList.indexOf(gi);

    const card = document.createElement('div');
    card.className = 'group-card';

    const nameLabel = document.createElement('label');
    nameLabel.className = 'field-label';
    nameLabel.textContent = (boxType === 'watch' ? '▶ Watch' : '⬇ Download') + ' Group Name (editable):';
    card.append(nameLabel);

    const nameInput = document.createElement('input');
    nameInput.type = 'text';
    nameInput.value = g.name || '';
    nameInput.placeholder = boxType === 'watch' ? 'e.g. Watch 1080p / Episode 1' : 'e.g. Download 1080p / 720p';
    nameInput.oninput = () => {
      g.name = nameInput.value;
    };
    card.append(nameInput);

    const boxLabel = document.createElement('label');
    boxLabel.className = 'field-label';
    boxLabel.textContent = 'Group Box Location:';
    card.append(boxLabel);

    const boxSelect = document.createElement('select');
    boxSelect.innerHTML = '<option value="watch">▶ Watch Box</option><option value="download">⬇ Download Box</option>';
    boxSelect.value = boxType;
    boxSelect.onchange = () => {
      g.box = boxSelect.value;
      renderGroups();
      document.getElementById('edit-status').textContent =
        'Moved "' + (g.name || 'Group') + '" to ' + (g.box === 'watch' ? 'Watch' : 'Download') + ' box. Click Save Page Changes to publish.';
    };
    card.append(boxSelect);

    const actions = document.createElement('div');
    actions.className = 'group-actions';

    const switchBtn = document.createElement('button');
    switchBtn.className = 'btn';
    switchBtn.type = 'button';
    switchBtn.textContent = boxType === 'watch' ? '⇄ Move to Download Box' : '⇄ Move to Watch Box';
    switchBtn.onclick = () => {
      g.box = boxType === 'watch' ? 'download' : 'watch';
      renderGroups();
      document.getElementById('edit-status').textContent =
        'Moved "' + (g.name || 'Group') + '" to ' + (g.box === 'watch' ? 'Watch' : 'Download') + ' box. Click Save Page Changes to publish.';
    };
    actions.append(switchBtn);

    const copyBtn = document.createElement('button');
    copyBtn.className = 'btn';
    copyBtn.type = 'button';
    copyBtn.textContent = boxType === 'watch' ? '📋 Copy to Download Box' : '📋 Copy to Watch Box';
    copyBtn.onclick = () => {
      const targetBox = boxType === 'watch' ? 'download' : 'watch';
      const clonedButtons = (g.buttons || []).map(b => ({ name: b.name || '', url: b.url || '' }));
      currentGroups.push({
        box: targetBox,
        name: g.name || (targetBox === 'watch' ? 'Watch Group' : 'Download Group'),
        buttons: clonedButtons,
      });
      renderGroups();
      document.getElementById('edit-status').textContent =
        'Copied "' + (g.name || 'Group') + '" to ' + (targetBox === 'watch' ? 'Watch' : 'Download') + ' box.';
    };
    actions.append(copyBtn);

    const upBtn = document.createElement('button');
    upBtn.className = 'btn';
    upBtn.type = 'button';
    upBtn.textContent = '↑ Up';
    upBtn.disabled = posInBox <= 0;
    upBtn.onclick = () => moveGroupWithinBox(gi, -1);
    actions.append(upBtn);

    const downBtn = document.createElement('button');
    downBtn.className = 'btn';
    downBtn.type = 'button';
    downBtn.textContent = '↓ Down';
    downBtn.disabled = posInBox === -1 || posInBox >= boxList.length - 1;
    downBtn.onclick = () => moveGroupWithinBox(gi, 1);
    actions.append(downBtn);

    const delBtn = document.createElement('button');
    delBtn.className = 'btn';
    delBtn.type = 'button';
    delBtn.textContent = '🗑️ Delete Group';
    delBtn.onclick = () => {
      currentGroups.splice(gi, 1);
      renderGroups();
      document.getElementById('edit-status').textContent = 'Group deleted locally. Click Save Page Changes to update MongoDB.';
    };
    actions.append(delBtn);

    card.append(actions);

    const buttons = g.buttons || (g.buttons = []);
    const btnContainer = document.createElement('div');
    buttons.forEach((bt, bi) => {
      const row = document.createElement('div');
      row.className = 'btn-row';

      const bNameLabel = document.createElement('label');
      bNameLabel.className = 'field-label';
      bNameLabel.textContent = 'Button #' + (bi + 1) + ' Name:';
      const bn = document.createElement('input');
      bn.type = 'text';
      bn.placeholder = boxType === 'watch' ? 'e.g. Watch 1080p / Episode 1' : 'e.g. Download 1080p (1.4 GB)';
      bn.value = bt.name || '';
      bn.oninput = () => {
        bt.name = bn.value;
      };

      const bUrlLabel = document.createElement('label');
      bUrlLabel.className = 'field-label';
      bUrlLabel.textContent = 'Button #' + (bi + 1) + ' Link URL:';
      const url = document.createElement('input');
      url.type = 'text';
      url.placeholder = boxType === 'watch' ? 'https://.../watch/CODE or /watch/CODE' : 'https://.../dl/CODE or /dl/CODE';
      url.value = bt.url || '';
      url.oninput = () => {
        bt.url = url.value;
      };

      const removeBtn = document.createElement('button');
      removeBtn.className = 'btn';
      removeBtn.type = 'button';
      removeBtn.style.marginTop = '6px';
      removeBtn.textContent = '✕ Remove Button #' + (bi + 1);
      removeBtn.onclick = () => {
        buttons.splice(bi, 1);
        renderGroups();
      };

      row.append(bNameLabel, bn, bUrlLabel, url, removeBtn);
      btnContainer.append(row);
    });
    card.append(btnContainer);

    const addBtn = document.createElement('button');
    addBtn.className = 'btn accent';
    addBtn.type = 'button';
    addBtn.style.marginTop = '10px';
    addBtn.style.width = '100%';
    addBtn.textContent = '＋ Add Button to "' + (g.name || 'Group') + '"';
    addBtn.onclick = () => {
      const nextNum = buttons.length + 1;
      const defaultBtnName = (boxType === 'watch' ? 'Watch ' : 'Download ') + nextNum;
      buttons.push({ name: defaultBtnName, url: '' });
      renderGroups();
    };
    card.append(addBtn);

    host.append(card);
  });
}

function addGroup(box = 'watch') {
  const slug = document.getElementById('page-select').value;
  if (!slug) {
    alert('Please select or create a page first before adding groups.');
    return;
  }
  const inputId = box === 'download' ? 'new-download-group-name' : 'new-watch-group-name';
  const nameInputEl = document.getElementById(inputId);
  const customName = nameInputEl ? nameInputEl.value.trim() : '';
  const count = currentGroups.filter(g => (g.box || 'watch') === box).length + 1;
  const defaultName = (box === 'download' ? 'Download Group ' : 'Watch Group ') + count;
  const finalName = customName || defaultName;
  if (nameInputEl) nameInputEl.value = '';

  currentGroups.push({
    box: box === 'download' ? 'download' : 'watch',
    name: finalName,
    buttons: [{ name: box === 'download' ? 'Direct Download' : 'Watch Online', url: '' }],
  });
  renderGroups();
  document.getElementById('edit-status').textContent =
    'Added "' + finalName + '" to the ' + (box === 'download' ? 'Download' : 'Watch') + ' box. Add button links and click Save Page Changes.';
}

function emptyBox(box) {
  const label = box === 'watch' ? 'Watch' : 'Download';
  const count = currentGroups.filter(g => (g.box || 'watch') === box).length;
  if (!count) {
    document.getElementById('edit-status').textContent = label + ' box is already empty.';
    return;
  }
  if (!confirm('Remove all ' + count + ' group(s) from the ' + label + ' box?')) return;
  currentGroups = currentGroups.filter(g => (g.box || 'watch') !== box);
  renderGroups();
  document.getElementById('edit-status').textContent = label + ' box cleared. Click Save Page Changes to publish.';
}

async function savePageEditor() {
  const slug = document.getElementById('page-select').value;
  if (!slug) {
    alert('Please choose a page to save.');
    return;
  }
  try {
    const cleanedGroups = currentGroups.map((g, idx) => {
      const box = (g.box || 'watch') === 'download' ? 'download' : 'watch';
      const name = (g.name || '').trim() || ((box === 'download' ? 'Download Group ' : 'Watch Group ') + (idx + 1));
      const buttons = (g.buttons || [])
        .map((b, bi) => ({
          name: (b.name || '').trim() || ((box === 'download' ? 'Download ' : 'Watch ') + (bi + 1)),
          url: (b.url || '').trim(),
        }))
        .filter(b => b.url.length > 0);
      return { box, name, buttons };
    });

    await api('/api/admin/pages/' + encodeURIComponent(slug), {
      method: 'PUT',
      body: JSON.stringify({
        title: document.getElementById('edit-title').value.trim(),
        overview: document.getElementById('edit-overview').value,
        poster_path: document.getElementById('edit-poster').value.trim(),
        release_date: document.getElementById('edit-date').value.trim(),
        rating: document.getElementById('edit-rating').value ? Number(document.getElementById('edit-rating').value) : null,
        media_type: document.getElementById('edit-type').value,
        category_ids: document.getElementById('edit-cats').value.split(',').map(x => x.trim()).filter(Boolean),
        groups: cleanedGroups,
      }),
    });
    await loadPageEditor();
    document.getElementById('edit-status').textContent = '✅ Saved to shared MongoDB! Watch & Download groups and ngrok button URLs are now live.';
  } catch (e) {
    document.getElementById('edit-status').textContent = '❌ Save failed: ' + e.message;
  }
}

async function deleteCurrentPage() {
  const slug = document.getElementById('page-select').value;
  if (!slug) return;
  if (!confirm('Permanently delete this catalog page from shared MongoDB?')) return;
  try {
    await api('/api/admin/pages/' + encodeURIComponent(slug), { method: 'DELETE' });
    document.getElementById('edit-status').textContent = 'Page deleted from shared MongoDB.';
    document.getElementById('page-select').value = '';
    currentGroups = [];
    renderGroups();
    await loadPageList();
  } catch (e) {
    document.getElementById('edit-status').textContent = e.message;
  }
}

async function addCategory() {
  const name = document.getElementById('cat-name').value.trim();
  if (!name) return;
  await api('/api/admin/categories', { method: 'POST', body: JSON.stringify({ name }) });
  document.getElementById('cat-name').value = '';
  loadCategories();
}

async function loadCategories() {
  const d = await api('/api/admin/categories');
  const box = document.getElementById('categories');
  box.innerHTML = '';
  d.items.forEach(x => {
    const row = document.createElement('div');
    row.className = 'result';
    row.textContent = x.name + ' (' + x.slug + ')';
    if (!['movies', 'web-series'].includes(x.slug)) {
      const b = document.createElement('button');
      b.className = 'btn';
      b.style.marginLeft = '8px';
      b.textContent = 'Delete';
      b.onclick = async () => {
        await api('/api/admin/categories/' + x.slug, { method: 'DELETE' });
        loadCategories();
      };
      row.append(' ', b);
    }
    box.append(row);
  });
}

loadCategories();
loadPageList();
loadUrls();
</script>`;

  return renderBaseLayout({
    title: 'Admin Panel · HITLER YT',
    headExtra,
    content,
  });
}

function renderWatchHtml(file, settings, streamBaseUrl, extra = {}) {
  const cfOrigin = validPublicUrl(streamBaseUrl) || settings.cloudflare_url || settings.backend_url || settings.base_url || '';
  const sizeMb = file.file_size ? (Number(file.file_size) / (1024 * 1024)).toFixed(2) : '0.00';
  const downloadsEnabled = settings.downloads_enabled !== false;
  const fsUser = String(extra.filestoreUsername || settings.filestore_bot_username || '').replace(/^@+/, '');
  const dlHref = downloadsEnabled
    ? (cfOrigin ? `${cfOrigin}/dl/${encodeURIComponent(file.short_code)}` : `/dl/${encodeURIComponent(file.short_code)}`)
    : (fsUser ? `https://t.me/${fsUser}?start=file_${encodeURIComponent(file.short_code)}` : (cfOrigin ? `${cfOrigin}/dl/${encodeURIComponent(file.short_code)}` : `/dl/${encodeURIComponent(file.short_code)}`));

  const watchGroups = Array.isArray(extra.watchGroups) ? extra.watchGroups : [];
  const groupIndex = Number.isFinite(extra.groupIndex) ? Math.max(0, extra.groupIndex) : 0;
  const buttonIndex = Number.isFinite(extra.buttonIndex) ? Math.max(0, extra.buttonIndex) : 0;
  const titleSlug = String(extra.titleSlug || '');
  const posterUrl = String(extra.posterUrl || '');
  const titlePage = extra.titlePage || null;
  const tpLangs = Array.isArray(titlePage && titlePage.languages) && titlePage.languages.length ? titlePage.languages.join(', ') : '';
  const tpGenres = Array.isArray(titlePage && titlePage.genres) && titlePage.genres.length ? titlePage.genres.slice(0, 2).join(', ') : '';
  const tpRating = titlePage && titlePage.rating ? Number(titlePage.rating).toFixed(1) : '';
  const tpYear = String((titlePage && (titlePage.release_date || titlePage.first_air_date)) || '').slice(0, 4);
  const groupName = (watchGroups[groupIndex] && watchGroups[groupIndex].name) || '';
  const curBtnName = (watchGroups[groupIndex] && watchGroups[groupIndex].buttons && watchGroups[groupIndex].buttons[buttonIndex] && watchGroups[groupIndex].buttons[buttonIndex].name) || 'Auto';

  const headExtra = `<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin><link rel="dns-prefetch" href="https://cdn.jsdelivr.net"><style>
  /* Play4u /watch/tt38984184 two-column theater layout */
  .watch-grid{display:grid;grid-template-columns:minmax(0,1fr) 310px;gap:18px;margin-top:14px;align-items:start}
  @media(max-width:960px){.watch-grid{grid-template-columns:1fr}}
  .p4u-stage{
    position:relative;width:100%;aspect-ratio:16/9;background:#000;
    border-radius:16px;overflow:hidden;border:1px solid rgba(255,255,255,.12);
    box-shadow:0 20px 50px rgba(0,0,0,.55);user-select:none;-webkit-tap-highlight-color:transparent;
  }
  .p4u-stage:fullscreen,.p4u-stage:-webkit-full-screen,.p4u-stage.is-pseudo-fs{
    position:fixed!important;inset:0!important;z-index:9999!important;
    width:100vw!important;height:100dvh!important;aspect-ratio:auto!important;
    border-radius:0!important;border:0!important;margin:0!important;
  }
  body.p4u-fs-lock{overflow:hidden!important}
  .watch-info-card{
    background:var(--bg-card,#121722);border:1px solid var(--line,rgba(255,255,255,.08));
    border-radius:16px;padding:18px;margin-top:14px;
  }
  .watch-info-card h1{font-size:clamp(1.15rem,2.6vw,1.55rem);margin-bottom:8px;word-break:break-word}
  .watch-meta-pills{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0 12px}
  .watch-meta-pills span{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);padding:4px 11px;border-radius:999px;font-size:12px;color:#cbd5e1}
  .watch-tools{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
  .watch-side{display:flex;flex-direction:column;gap:14px}
  .watch-side-card{background:var(--bg-card,#121722);border:1px solid var(--line,rgba(255,255,255,.08));border-radius:16px;padding:16px}
  .watch-side-card h3{font-size:14px;margin-bottom:10px;color:#fff}
  .ext-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
  @media(min-width:961px){.watch-side{position:sticky;top:88px}}
  .ext-btn{display:flex;align-items:center;justify-content:center;padding:10px;border-radius:10px;background:#161d2c;border:1px solid rgba(255,255,255,.12);color:#fff;font-size:12px;font-weight:700;text-decoration:none}
  .ext-btn:hover{border-color:#3b82f6;background:#1c2538}
  .p4u-backdrop {
    position: absolute; inset: 0;
    background-size: cover; background-position: center;
    filter: blur(18px) brightness(0.45) saturate(1.2);
    transform: scale(1.08);
    z-index: 0;
    pointer-events: none;
    transition: opacity .35s ease;
  }
  .p4u-stage.is-playing .p4u-backdrop { opacity: 0; }
  .p4u-stage.is-playing #centerPlayBtn { opacity: 0; pointer-events: none; }
  .p4u-stage.is-playing.controls-hidden .p4u-top { opacity: 0; pointer-events: none; }

  .p4u-stage custom-player {
    position: relative;
    z-index: 1;
    width: 100%;
    height: 100%;
    display: block;
    background: transparent;
    object-fit: contain;
  }
  custom-player.player-fit-cover, custom-player.player-fit-cover::part(video) { object-fit: cover !important; }
  custom-player.player-fit-contain, custom-player.player-fit-contain::part(video) { object-fit: contain !important; }

.p4u-below-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    margin-top: 10px;
  }
  .p4u-below-bar .p4u-ep-pill, .p4u-below-bar .p4u-up-btn {
    padding: 8px 14px; font-size: 12px; border-radius: 10px;
  }
  @media (max-width: 600px) {
    .p4u-top { padding: 8px 10px 12px !important; }
    .p4u-circle-btn, .p4u-back-btn { width: 32px !important; height: 32px !important; }
    .p4u-below-bar { gap: 6px; }
    .p4u-below-bar .p4u-ep-pill, .p4u-below-bar .p4u-up-btn { padding: 7px 10px; font-size: 11px; }
  }

  /* Center Play Triangle */
  .p4u-center-play {
    position: absolute; z-index: 15; left: 50%; top: 50%; transform: translate(-50%, -50%);
    width: 72px; height: 72px; border: 0; background: transparent; color: #fff;
    display: flex; align-items: center; justify-content: center; cursor: pointer;
    filter: drop-shadow(0 6px 24px rgba(0,0,0,.75));
    transition: transform .18s ease, opacity .2s ease;
  }
  .p4u-center-play:hover { transform: translate(-50%, -50%) scale(1.1); }
  .p4u-center-play svg { width: 52px; height: 52px; fill: #fff; }
  .p4u-stage.is-playing .p4u-center-play { opacity: 0; pointer-events: none; }

  /* Loading Spinner */
  .p4u-loading {
    position: absolute; inset: 0; z-index: 14; display: none;
    align-items: center; justify-content: center; pointer-events: none;
    background: rgba(0,0,0,.25);
  }
  .p4u-loading.active { display: flex; }
  .p4u-spinner {
    width: 44px; height: 44px; border-radius: 50%;
    border: 3px solid rgba(255,255,255,.18); border-top-color: #3b82f6;
    animation: p4u-spin .75s linear infinite;
  }
  @keyframes p4u-spin { to { transform: rotate(360deg); } }

  /* Top Overlay */
  .p4u-top {
    position: absolute; top: 0; left: 0; right: 0; z-index: 30;
    padding: max(14px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) 28px max(16px, env(safe-area-inset-left));
    background: linear-gradient(180deg, rgba(0,0,0,.85) 0%, rgba(0,0,0,.4) 65%, transparent 100%);
    display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
    transition: opacity .22s ease, visibility .22s ease;
  }
  .p4u-title-wrap { display: flex; align-items: flex-start; gap: 10px; min-width: 0; flex: 1; }
  .p4u-back-btn {
    width: 38px; height: 38px; border-radius: 50%; border: 1px solid rgba(255,255,255,.16);
    background: rgba(15,18,28,.75); color: #fff; display: inline-flex; align-items: center; justify-content: center;
    flex: 0 0 auto; cursor: pointer;  text-decoration: none;
  }
  .p4u-back-btn:hover { background: rgba(59,130,246,.35); border-color: rgba(59,130,246,.6); }
  .p4u-titles { min-width: 0; }
  .p4u-title {
    font-family: var(--font-display, system-ui); font-size: clamp(14px, 2.4vw, 18px);
    font-weight: 800; color: #fff; line-height: 1.25;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .p4u-sub {
    font-size: 12px; color: #9ca3af; margin-top: 2px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .p4u-sub .p4u-lang { color: #38bdf8; font-weight: 600; }

  .p4u-top-actions { display: flex; align-items: center; gap: 8px; flex: 0 0 auto; flex-wrap: wrap; justify-content: flex-end; }
  .p4u-circle-btn {
    width: 38px; height: 38px; border-radius: 50%; border: 1px solid rgba(255,255,255,.16);
    background: rgba(15,18,28,.78); color: #f8fafc; display: inline-flex; align-items: center; justify-content: center;
    cursor: pointer;  transition: background .15s, border-color .15s, transform .12s;
  }
  .p4u-circle-btn:hover { background: rgba(139,92,246,.35); border-color: rgba(139,92,246,.7); transform: scale(1.05); }
  .p4u-circle-btn svg { width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }

  /* Bottom Overlay */
  .p4u-bottom {
    position: absolute; left: 0; right: 0; bottom: 0; z-index: 30;
    padding: 36px max(16px, env(safe-area-inset-right)) max(14px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
    background: linear-gradient(0deg, rgba(0,0,0,.92) 0%, rgba(0,0,0,.62) 60%, transparent 100%);
    display: flex; flex-direction: column; gap: 10px;
    transition: opacity .22s ease, visibility .22s ease;
  }

  /* Episode Prev/Next Pills */
  .p4u-ep-nav { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .p4u-ep-pill {
    padding: 7px 14px; border-radius: 8px; border: 1px solid rgba(255,255,255,.18);
    background: rgba(15,18,28,.76); color: #fff; font-size: 12px; font-weight: 700;
    cursor: pointer;  transition: background .15s, border-color .15s;
  }
  .p4u-ep-pill:hover:not(:disabled) { background: rgba(59,130,246,.3); border-color: rgba(59,130,246,.6); }
  .p4u-ep-pill:disabled { opacity: .42; cursor: not-allowed; color: #9ca3af; }

  /* Progress / Scrubber */
  .p4u-progress-row { display: flex; align-items: center; gap: 10px; }
  .p4u-time { font-size: 11px; font-weight: 700; color: #cbd5e1; min-width: 42px; font-variant-numeric: tabular-nums; }
  .p4u-time.right { text-align: right; }
  .p4u-scrub {
    position: relative; flex: 1; height: 6px; border-radius: 999px;
    background: rgba(255,255,255,.22); cursor: pointer; touch-action: none;
  }
  .p4u-scrub-fill {
    position: absolute; left: 0; top: 0; bottom: 0; width: 0%;
    border-radius: 999px; background: linear-gradient(90deg, #3b82f6, #8b5cf6);
  }
  .p4u-scrub-thumb {
    position: absolute; top: 50%; left: 0%; transform: translate(-50%, -50%);
    width: 14px; height: 14px; border-radius: 50%; background: #fff;
    box-shadow: 0 0 8px rgba(59,130,246,.8);
  }

  /* Bottom Control Row */
  .p4u-bar { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .p4u-bar-left, .p4u-bar-right { display: flex; align-items: center; gap: 10px; }
  .p4u-icon-btn {
    border: 0; background: transparent; color: #fff; width: 34px; height: 34px;
    display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
    border-radius: 8px; transition: background .15s;
  }
  .p4u-icon-btn:hover { background: rgba(255,255,255,.12); }
  .p4u-icon-btn svg { width: 20px; height: 20px; fill: currentColor; }
  .p4u-vol-range { width: 72px; accent-color: #3b82f6; cursor: pointer; }
  @media (max-width: 540px) { .p4u-vol-range { display: none; } }

  .p4u-up-btn {
    border: 1px solid rgba(255,255,255,.16); background: rgba(15,18,28,.75); color: #fff;
    padding: 6px 12px; border-radius: 8px; font-size: 12px; font-weight: 800; letter-spacing: .04em;
    display: inline-flex; align-items: center; gap: 5px; cursor: pointer; transition: background .15s, border-color .15s;
  }
  .p4u-up-btn:hover { background: rgba(139,92,246,.32); border-color: rgba(139,92,246,.65); }
  .p4u-up-btn.is-active { background: rgba(59,130,246,.3); border-color: rgba(59,130,246,.75); color: #dbeafe; }

  /* Controls Hidden on Tap or Button */
  .p4u-stage.controls-hidden .p4u-top,
  .p4u-stage.controls-hidden .p4u-bottom,
  .p4u-stage.controls-hidden .p4u-center-play,
  .p4u-stage.controls-hidden .p4u-pop {
    opacity: 0 !important;
    visibility: hidden !important;
    pointer-events: none !important;
    display: none !important;
  }

  /* Upward / Stage Popups (Quality/Switch, External Player) */
  .p4u-pop {
    position: absolute; z-index: 60; min-width: 210px; max-width: min(300px, 88vw);
    max-height: min(58dvh, 340px); overflow-y: auto;
    background: rgba(12,15,24,.97); border: 1px solid rgba(139,92,246,.42);
    border-radius: 14px; padding: 6px; display: none; flex-direction: column; gap: 2px;
    box-shadow: 0 18px 40px rgba(0,0,0,.7); 
  }
  .p4u-pop.open { display: flex; }
  .p4u-pop.quality-pop { right: 16px; bottom: 14px; }
  .p4u-pop.external-pop { right: 16px; top: 60px; }
  .p4u-pop .pop-title { font-size: 10px; color: #93c5fd; padding: 6px 10px 4px; text-transform: uppercase; font-weight: 800; letter-spacing: .06em; }
  .p4u-pop button, .p4u-pop a {
    display: block; width: 100%; text-align: left; border: 0; background: transparent;
    color: #f1f5f9; padding: 9px 11px; border-radius: 9px; font-size: 13px; font-weight: 600;
    cursor: pointer; text-decoration: none;
  }
  .p4u-pop button:hover, .p4u-pop a:hover { background: rgba(59,130,246,.22); }
  .p4u-pop button.active-opt { background: rgba(59,130,246,.2); color: #93c5fd; }

  /* Allow taps on empty top/bottom gradient areas to toggle controls; only buttons capture clicks */
  .p4u-top, .p4u-bottom { pointer-events: none !important; }
  .p4u-top button, .p4u-top a, .p4u-bottom button, .p4u-bottom input, .p4u-bottom select, .p4u-bottom .p4u-scrub { pointer-events: auto !important; }
  @media (max-width: 600px) {
    .p4u-top { padding: 8px 10px 14px !important; }
    .p4u-bottom { padding: 18px 10px 8px !important; gap: 6px !important; }
    .p4u-circle-btn, .p4u-back-btn { width: 32px !important; height: 32px !important; }
    .p4u-ep-pill { padding: 4px 10px !important; font-size: 11px !important; }
  }

  /* Inline Episodes / Seasons & EXTRA side/below card */
  .side-eps{display:flex;flex-direction:column;gap:10px;max-height:540px}
  .side-season-bar{display:flex;flex-wrap:wrap;gap:6px}
  .side-season-bar button{border:1px solid rgba(255,255,255,.15);background:#151b29;color:#cbd5e1;border-radius:999px;padding:6px 12px;font-size:11px;font-weight:800;cursor:pointer}
  .side-season-bar button.active{background:linear-gradient(125deg,#3b82f6,#8b5cf6);color:#fff;border-color:transparent}
  .side-ep-tools{display:flex;flex-direction:column;gap:8px}
  .side-ep-tools select,.side-ep-tools input{width:100%;min-height:38px;border:1px solid rgba(255,255,255,.14);border-radius:10px;background:#0b0e16;color:#fff;padding:8px 10px;font-size:12px;outline:none}
  .side-eps-head{display:flex;align-items:center;justify-content:space-between;gap:8px}
  .side-eps-expand-btn{padding:4px 10px;border-radius:8px;border:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.07);color:#e2e8f0;font-size:11px;font-weight:700;cursor:pointer}
  .side-eps-expand-btn:hover{border-color:#ff7a00;color:#fff}
  .side-eps.is-expanded{max-height:none!important}
  .side-eps.is-expanded .side-ep-list{max-height:none!important;overflow-y:visible!important}
  .side-ep-list{display:flex;flex-direction:column;gap:6px;overflow-y:auto;max-height:320px;padding-right:2px}
  .side-ep-btn{display:flex;align-items:center;gap:8px;padding:9px 11px;border-radius:10px;background:#141a28;border:1px solid rgba(255,255,255,.08);color:#e2e8f0;text-decoration:none;font-size:12px;font-weight:700}
  .side-ep-btn:hover{border-color:rgba(139,92,246,.5);background:#192133}
  .side-ep-btn.active{border-color:#3b82f6;background:rgba(59,130,246,.2);color:#fff}
  .side-ep-btn .ep-tag{background:rgba(139,92,246,.25);color:#c4b5fd;padding:2px 7px;border-radius:6px;font-size:10px;font-weight:800;flex:0 0 auto}
  .side-ep-btn .ep-name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .side-ep-count{font-size:11px;color:#9ca3af}
  .audio-track-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px}
  .audio-track-select{background:#0b0e16;color:#fff;border:1px solid rgba(59,130,246,.35);border-radius:10px;padding:8px 12px;font-size:12px;font-weight:700;min-width:190px;outline:none}
  .audio-track-status{font-size:12px;color:#93c5fd}

  .toast {
    position: fixed; bottom: 84px; left: 50%; transform: translateX(-50%);
    background: rgba(12,16,26,.95); border: 1px solid rgba(59,130,246,.45);
    color: #fff; padding: 9px 16px; border-radius: 10px; font-size: 13px;
    opacity: 0; pointer-events: none; transition: opacity .2s; z-index: 10050;
  }
  .toast.active { opacity: 1; }
  
  /* Mobile Vertical: full edge-to-edge player + touch-scrollable popups */
  @media (max-width: 768px) {
    .watch-grid { margin-top: 8px; gap: 12px; }
    .p4u-stage:not(:fullscreen):not(:-webkit-full-screen):not(.is-pseudo-fs):not(.is-landscape-rot) {
      width: 100% !important;
      max-width: 100% !important;
      margin-left: 0 !important;
      margin-right: 0 !important;
      border-radius: 14px !important;
    }
    .p4u-stage:not(:fullscreen):not(:-webkit-full-screen):not(.is-pseudo-fs) .p4u-pop.open {
      position: fixed !important;
      left: 12px !important;
      right: 12px !important;
      bottom: 14px !important;
      top: auto !important;
      width: auto !important;
      max-width: none !important;
      max-height: 68dvh !important;
      overflow-y: auto !important;
      -webkit-overflow-scrolling: touch;
      touch-action: pan-y;
      overscroll-behavior: contain;
      z-index: 10020 !important;
    }
    .p4u-stage.is-pseudo-fs .p4u-pop.open,
    .p4u-stage:fullscreen .p4u-pop.open,
    .p4u-stage:-webkit-full-screen .p4u-pop.open {
      max-height: calc(100dvh - 80px) !important;
      overflow-y: auto !important;
      -webkit-overflow-scrolling: touch;
      touch-action: pan-y;
      overscroll-behavior: contain;
    }
    .audio-track-row { width: 100%; }
    .audio-track-select { flex: 1 1 180px; min-width: 0; max-width: 100%; }
  }
  /* Mobile Horizontal (Landscape): fit entire player in viewport */
  @media (max-height: 520px) and (orientation: landscape) {
    .p4u-stage:not(:fullscreen):not(:-webkit-full-screen):not(.is-pseudo-fs) {
      aspect-ratio: auto !important;
      height: 82dvh !important;
      max-height: 82dvh !important;
    }
  }
  .p4u-pop {
    -webkit-overflow-scrolling: touch;
    touch-action: pan-y;
    overscroll-behavior: contain;
  }

  /* Polished Watch UI */
  .p4u-stage{border:1px solid rgba(99,102,241,.28)!important;box-shadow:0 24px 60px rgba(0,0,0,.68),0 0 0 1px rgba(255,255,255,.04) inset!important}
  .p4u-below-bar{background:rgba(15,20,32,.78);border:1px solid rgba(255,255,255,.08);border-radius:14px;padding:8px 10px;}
  .p4u-below-bar .p4u-ep-pill,.p4u-below-bar .p4u-up-btn{transition:transform .15s,background .15s,border-color .15s}
  .p4u-below-bar .p4u-ep-pill:hover:not(:disabled),.p4u-below-bar .p4u-up-btn:hover{transform:translateY(-1px);border-color:rgba(59,130,246,.55);background:rgba(30,41,66,.92)}
  .watch-info-card,.watch-side-card{background:linear-gradient(160deg,rgba(18,23,36,.95),rgba(11,15,24,.98))!important;border:1px solid rgba(255,255,255,.09)!important;box-shadow:0 14px 36px rgba(0,0,0,.42)}
  .watch-meta-pills span{background:rgba(59,130,246,.1)!important;border-color:rgba(59,130,246,.24)!important;color:#dbeafe!important;font-weight:700}
  .audio-track-select{transition:border-color .15s}
  .audio-track-select:focus,.audio-track-select:hover{border-color:#60a5fa}
  .p4u-stage .p4u-center-play { display: none !important; }
  
  /* Enhanced Watch UI & Mobile Mini-App Polish */
  .p4u-stage{border:1px solid rgba(139,92,246,.32)!important;box-shadow:0 24px 64px rgba(0,0,0,.75),0 0 28px rgba(59,130,246,.12)!important}
  .p4u-below-bar{backdrop-filter:blur(14px);box-shadow:0 10px 28px rgba(0,0,0,.35)}
  .p4u-up-btn,.p4u-ep-pill{transition:transform .16s ease,border-color .16s ease,background .16s ease,box-shadow .16s ease}
  .p4u-up-btn:hover,.p4u-ep-pill:hover:not(:disabled){transform:translateY(-1px);box-shadow:0 6px 16px rgba(59,130,246,.2)}
  .side-ep-btn.active{box-shadow:0 6px 18px rgba(255,42,75,.22)}
  body{padding-bottom:env(safe-area-inset-bottom,0px)}

  .p4u-pop { z-index: 80 !important; max-height: 72%; overflow-y: auto; -webkit-overflow-scrolling: touch; }
  .ext-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  @media(min-width:961px){.watch-side{position:sticky;top:88px}}
  .p4u-speed-sel {
    background: rgba(15,18,28,.85); color: #fff; border: 1px solid rgba(255,255,255,.18);
    border-radius: 8px; padding: 4px 8px; font-size: 11px; font-weight: 700; cursor: pointer; outline: none;
  }
  .p4u-stage.is-landscape-rot{
    position:fixed!important;top:50%!important;left:50%!important;
    width:100dvh!important;height:100vw!important;max-width:none!important;max-height:none!important;
    aspect-ratio:auto!important;margin:0!important;border-radius:0!important;border:0!important;
    transform:translate(-50%,-50%) rotate(90deg)!important;transform-origin:center center!important;
    z-index:99999!important;
  }
  .p4u-show-ctrl-pill{
    position:absolute;right:14px;bottom:14px;z-index:58;
    display:none;align-items:center;gap:6px;height:32px;padding:0 12px;
    border-radius:999px;border:1px solid rgba(255,122,0,.55);
    background:rgba(11,14,20,.88);backdrop-filter:blur(10px);
    color:#fde68a;font-size:11.5px;font-weight:800;cursor:pointer;
    box-shadow:0 8px 24px rgba(0,0,0,.65);
  }
  .p4u-stage.controls-hidden .p4u-show-ctrl-pill{display:inline-flex!important}
  @media(max-width:640px){
    .p4u-top{padding:8px 10px 12px!important;gap:6px!important}
    .p4u-circle-btn,.p4u-back-btn{width:30px!important;height:30px!important}
    .p4u-below-bar{flex-direction:column!important;align-items:stretch!important;gap:8px!important;padding:10px!important}
    .p4u-below-bar > div{display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:6px!important;width:100%!important}
    .p4u-below-bar .p4u-up-btn{width:100%!important;justify-content:center!important;padding:0 8px!important;height:36px!important;font-size:11.5px!important}
    .p4u-below-bar .p4u-ep-pill{width:100%!important;justify-content:center!important;height:36px!important}
  }
</style>`;

  const content = `
<div class="p4u-stage-outer">
  <div class="p4u-stage" id="playerWrapper">
  ${posterUrl ? `<div class="p4u-backdrop" style="background-image:url('${escapeHtml(posterUrl)}')"></div>` : ''}
  <custom-player id="moviPlayer" ${posterUrl ? `poster="${escapeHtml(posterUrl)}"` : ''} playsinline controls preload="auto" spinnerdelay="400" subtitlepicker fastseek resume persist theme="dark" themecolor="#ff7a00" tabindex="0"></custom-player>
  <div class="p4u-loading" id="playerLoading"><div class="p4u-spinner"></div></div>
<div class="p4u-top">
    <div class="p4u-title-wrap">
      <a class="p4u-back-btn" href="${titleSlug ? '/title/' + encodeURIComponent(titleSlug) : '/'}" title="Back" aria-label="Back">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M19 12H5"/><path d="M12 19l-7-7 7-7"/></svg>
      </a>
      <div class="p4u-titles">
        <div class="p4u-title">${escapeHtml(file.filename || 'Media')}${groupName ? ' · ' + escapeHtml(groupName) : ''}</div>
        <div class="p4u-sub">${escapeHtml(sizeMb)} MB · <span class="p4u-lang">${escapeHtml(curBtnName)}</span></div>
      </div>
    </div>
    <div class="p4u-top-actions">
      <button type="button" class="p4u-circle-btn" id="pcLaptopBtn" title="External Player" aria-label="External Player"><svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M2 20h20"/></svg></button>
<button type="button" class="p4u-circle-btn" id="pcRetryBtn" title="Retry" aria-label="Retry"><svg viewBox="0 0 24 24"><path d="M20 7v5h-5"/><path d="M4.8 9a8 8 0 0 1 13.4-2L20 12M4 17v-5h5"/><path d="M19.2 15a8 8 0 0 1-13.4 2L4 12"/></svg></button>
      <button type="button" class="p4u-circle-btn" id="pcShareBtn" title="Share" aria-label="Share"><svg viewBox="0 0 24 24"><circle cx="18" cy="5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="19" r="3"/><line x1="8.59" y1="13.51" x2="15.42" y2="17.49"/><line x1="15.41" y1="6.51" x2="8.59" y2="10.49"/></svg></button>
    </div>
  </div>
  <div class="p4u-pop quality-pop" id="switchPop" role="menu"><div class="pop-title">Switch Quality / Stream</div><div id="switchPopList"></div></div>
  <div class="p4u-pop external-pop" id="laptopPop" role="menu"><div class="pop-title">Open in External Player</div><div id="laptopPopList"></div></div>
    </div>
</div>
<div class="watch-grid">
  <div>
    ${(watchGroups.length > 1 || (watchGroups[0] && Array.isArray(watchGroups[0].buttons) && watchGroups[0].buttons.length > 1)) ? `<div class="p4u-below-bar">
      <button type="button" class="p4u-ep-pill" id="prevGroupBtn" disabled>← Previous</button>
      <button type="button" class="p4u-up-btn" id="pcSwitchBtn" title="Switch Quality / Stream">⇄ Switch (${escapeHtml(curBtnName)})</button>
      <button type="button" class="p4u-up-btn" id="episodesDrawerBtn">Episodes</button>
      <button type="button" class="p4u-ep-pill" id="nextGroupBtn" disabled>Next Episode →</button>
    </div>` : ''}
    ${(watchGroups.length > 1 || (watchGroups[0] && Array.isArray(watchGroups[0].buttons) && watchGroups[0].buttons.length > 1)) ? `<div class="watch-side-card side-eps" id="sideEpsCard" style="margin-top:14px"><div class="side-eps-head"><h3>Episodes / Playlist</h3><button type="button" class="side-eps-expand-btn" id="sideEpsExpandBtn">⤢ Expand</button></div><div class="side-season-bar" id="sideSeasonBar"></div><div class="side-ep-tools"><select id="seasonFilter" aria-label="Select season"><option value="all">All Seasons</option></select><input id="episodeSearch" type="search" placeholder="Search EP…"></div><div class="side-ep-list" id="sideEpList"></div><div class="side-ep-count" id="episodeCount"></div></div>` : ''}
    <div class="watch-info-card">
      <h1>${escapeHtml(file.filename || 'Media')}</h1>
      <div class="watch-meta-pills">
        <span>${escapeHtml(sizeMb)} MB</span>
        <span>${escapeHtml(file.access_count || 0)} views</span>
        ${groupName ? `<span>${escapeHtml(groupName)}</span>` : ''}
        ${tpYear ? `<span>${escapeHtml(tpYear)}</span>` : ''}
        ${tpRating ? `<span>★ ${escapeHtml(tpRating)}</span>` : ''}
        ${tpLangs ? `<span>🌐 Languages: ${escapeHtml(tpLangs)}</span>` : ''}
        ${tpGenres ? `<span>🎭 ${escapeHtml(tpGenres)}</span>` : ''}
      </div>
      <div class="watch-tools">
        ${downloadsEnabled ? `<a class="btn btn-accent" id="infoDlBtn" href="${escapeHtml(dlHref)}" download>⬇ Download</a>` : ''}
        ${fsUser ? `<a class="btn" id="tgBotBtn" href="https://t.me/${encodeURIComponent(fsUser)}?start=file_${encodeURIComponent(file.short_code)}" target="_blank" rel="noopener" style="background:linear-gradient(135deg,#0ea5e9,#2563eb);color:#fff;border:0">✈ Get in Telegram</a>` : (!downloadsEnabled ? `<a class="btn btn-accent" id="infoDlBtn" href="${escapeHtml(dlHref)}" target="_blank" rel="noopener">⬇ Download</a>` : '')}
        <button type="button" class="btn" onclick="copyTextSafe(location.href,'Watch link copied!')">Copy Watch Link</button>
        <button type="button" class="btn" onclick="copyTextSafe(STREAM_URL,'Stream URL copied!')">Copy Stream URL</button>
      </div>
    </div>
  </div>
  <aside class="watch-side">
    <div class="watch-side-card">
      <h3>Open in External Player</h3>
      <div class="ext-grid" id="sideExtGrid"></div>
    </div>
  </aside>
</div>
<div class="toast" id="toast"><span id="toast-message">Done</span></div>
<script>
let SHORT_CODE = ${safeJsonForScript(file.short_code)};
let STREAM_ORIGIN = (${safeJsonForScript(cfOrigin)} || window.location.origin).replace(/\\/+$/, '');
const PLAY_ORIGIN = window.location.origin;
let PROXY_STREAM_URL = PLAY_ORIGIN + '/stream/' + SHORT_CODE;
let DIRECT_STREAM_URL = STREAM_ORIGIN + '/stream/' + SHORT_CODE;
const HAS_DIRECT_TUNNEL = /^https:\\/\\//i.test(STREAM_ORIGIN) && !STREAM_ORIGIN.includes('vercel.app') && !STREAM_ORIGIN.includes('pages.dev') && !STREAM_ORIGIN.includes('ngrok');
const IS_SAME_VPS_HOST = !PLAY_ORIGIN.includes('vercel.app') && !PLAY_ORIGIN.includes('pages.dev');
/* MOVI_PROXY_STRICT_V156 */ let STREAM_URL = PROXY_STREAM_URL;
const FILE_NAME = ${safeJsonForScript(file.filename || 'video.mkv')};
const EXT_FILE_PART = '/' + encodeURIComponent(FILE_NAME || 'video.mkv');
let EXTERNAL_STREAM_URL = (IS_SAME_VPS_HOST ? PROXY_STREAM_URL : DIRECT_STREAM_URL) + EXT_FILE_PART;
const DOWNLOADS_ENABLED = ${safeJsonForScript(downloadsEnabled)};
const FILESTORE_BOT = ${safeJsonForScript(fsUser)};
let DL_URL = DOWNLOADS_ENABLED
  ? (PLAY_ORIGIN + '/dl/' + SHORT_CODE)
  : (FILESTORE_BOT ? ('https://t.me/' + FILESTORE_BOT + '?start=file_' + SHORT_CODE) : (PLAY_ORIGIN + '/dl/' + SHORT_CODE));
const PLAYER_MIME = ${safeJsonForScript(file.mime_type || 'video/mp4')};
const INTENT_MIME = 'video/*';
const WATCH_GROUPS = ${safeJsonForScript(watchGroups)};
const TITLE_SLUG = ${safeJsonForScript(titleSlug)};
let GROUP_INDEX = ${safeJsonForScript(groupIndex)};
let BUTTON_INDEX = ${safeJsonForScript(buttonIndex)};

const wrapper = document.getElementById('playerWrapper');
const mp = document.getElementById('moviPlayer');
const loadingEl = document.getElementById('playerLoading');
let currentAudioTrackIdx = 0;

function activeEl() {
  return mp;
}

function showToast(msg) {
  const t = document.getElementById('toast');
  const m = document.getElementById('toast-message');
  if (m) m.textContent = msg || 'Done';
  t?.classList.add('active');
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => t?.classList.remove('active'), 2400);
}
function showLoading() { loadingEl?.classList.add('active'); clearTimeout(showLoading._t); showLoading._t = setTimeout(hideLoading, 25000); }
function hideLoading() { clearTimeout(showLoading._t); loadingEl?.classList.remove('active'); }
function fmtTime(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return h > 0 ? \`\${h}:\${String(m).padStart(2,'0')}:\${String(s).padStart(2,'0')}\` : \`\${m}:\${String(s).padStart(2,'0')}\`;
}

function extractWatchCode(url) {
  if (!url) return null;
  const s = String(url);
  const m = s.match(/(?:^|\\/)watch\\/([A-Za-z0-9_-]{3,64})(?:\\/|$|\\?|#)/i);
  if (m) return m[1];
  const q = s.match(/[?&]path=([A-Za-z0-9_-]{3,64})(?:&|$|#)/i);
  return q ? q[1] : null;
}
function getAppDefaultQuality() {
  try {
    const cp = JSON.parse(localStorage.getItem('cp_prefs_v1') || '{}');
    if (cp && cp.defaultQuality && cp.defaultQuality !== 'auto') return String(cp.defaultQuality).toLowerCase();
  } catch (_) {}
  try { return String(localStorage.getItem('ddstream:pref_quality') || '').toLowerCase(); } catch (_) { return ''; }
}
function matchQualityIdx(btns, pref) {
  if (!Array.isArray(btns) || !btns.length) return 0;
  const q = String(pref || '').trim().toLowerCase().replace(/[^a-z0-9]+/g, '');
  if (!q || q === 'auto') return 0;
  const exact = btns.findIndex(b => String((b && b.name) || '').trim().toLowerCase().replace(/[^a-z0-9]+/g, '') === q);
  if (exact >= 0) return exact;
  const num = q.replace(/p$/, '');
  const tok = btns.findIndex(b => {
    const nm = String((b && b.name) || '').toLowerCase();
    if (num && new RegExp('(^|[^0-9])' + num + '(p|[^0-9]|$)').test(nm)) return true;
    if (q === '1080p' && /\\bfhd\\b|full\\s*hd/i.test(nm)) return true;
    if (q === '720p' && /\\bhd\\b/i.test(nm) && !/1080|480|full\\s*hd/i.test(nm)) return true;
    return false;
  });
  return tok >= 0 ? tok : 0;
}
function preferredButtonForGroup(gi) {
  const g = WATCH_GROUPS[gi];
  const btns = (g && g.buttons) || [];
  if (!btns.length) return 0;
  const pref = getAppDefaultQuality();
  if (pref && pref !== 'auto') return matchQualityIdx(btns, pref);
  return BUTTON_INDEX < btns.length ? BUTTON_INDEX : 0;
}
function watchHrefFor(gi, bi) {
  const g = WATCH_GROUPS[gi];
  if (!g || !g.buttons || !g.buttons[bi]) return null;
  const code = extractWatchCode(g.buttons[bi].url);
  if (!code) return g.buttons[bi].url;
  const p = new URLSearchParams();
  if (TITLE_SLUG) p.set('title', TITLE_SLUG);
  p.set('g', String(gi));
  p.set('b', String(bi));
  const navCode = (!TITLE_SLUG && g.mix_code) ? g.mix_code : code;
  return '/watch/' + navCode + '?' + p.toString();
}
function goToGroupButton(gi, bi) {
  const g = WATCH_GROUPS[gi];
  const btn = g && g.buttons && g.buttons[bi];
  const href = watchHrefFor(gi, bi);
  if (!btn || !href) return;
  const newCode = extractWatchCode(btn.url);
  if (!newCode) {
    window.location.href = href;
    return;
  }
  const sameGroup = (gi === GROUP_INDEX);
  let resumePos = 0;
  if (sameGroup) {
    try { resumePos = Math.max(Number(activeEl() && activeEl().currentTime) || 0, Number(getMediaEl() && getMediaEl().currentTime) || 0); } catch (_) {}
  } else {
    try { resumePos = parseFloat(localStorage.getItem('ddstream:pos:' + newCode)) || 0; } catch (_) {}
  }

  SHORT_CODE = newCode;
  GROUP_INDEX = gi;
  BUTTON_INDEX = bi;
  PROXY_STREAM_URL = PLAY_ORIGIN + '/stream/' + SHORT_CODE;
  DIRECT_STREAM_URL = STREAM_ORIGIN + '/stream/' + SHORT_CODE;
  STREAM_URL = PROXY_STREAM_URL;
  BACKEND_STREAM_URL = PROXY_STREAM_URL;
  EXTERNAL_STREAM_URL = (IS_SAME_VPS_HOST ? PROXY_STREAM_URL : DIRECT_STREAM_URL) + EXT_FILE_PART;
  DL_URL = DOWNLOADS_ENABLED
    ? (PLAY_ORIGIN + '/dl/' + SHORT_CODE)
    : (FILESTORE_BOT ? ('https://t.me/' + FILESTORE_BOT + '?start=file_' + SHORT_CODE) : (PLAY_ORIGIN + '/dl/' + SHORT_CODE));
  RESUME_KEY = 'ddstream:pos:' + SHORT_CODE;

  triedSoftDecode = false;
  usedBackendFallback = false;
  stallRetries = 0;
  recoveryInFlight = false;
  clearStallWatch();

  try { history.replaceState(null, '', href); } catch (_) {}
  try {
    const dlEl = document.getElementById('infoDlBtn');
    if (dlEl) dlEl.href = DL_URL;
    const prevEl = document.getElementById('prevGroupBtn');
    const nextEl = document.getElementById('nextGroupBtn');
    if (prevEl) prevEl.disabled = GROUP_INDEX <= 0;
    if (nextEl) nextEl.disabled = GROUP_INDEX >= WATCH_GROUPS.length - 1;
    document.querySelectorAll('#sideEpList .side-ep-btn').forEach((el) => {
      el.classList.toggle('active', Number(el.dataset.gidx) === GROUP_INDEX);
    });
    if (typeof renderSwitchMenu === 'function') renderSwitchMenu();
    if (typeof window.__refreshWatchBundleButtons === 'function') window.__refreshWatchBundleButtons();
    if (typeof window.__refreshExternalPlayers === 'function') window.__refreshExternalPlayers();
  } catch (_) {}

  const label = [g.name, btn.name].filter(Boolean).join(' · ') || 'Source';
  loadStreamOnActive(STREAM_URL, resumePos, 'Switched to ' + label);
}

function forceUnmuteActive() {
  const el = activeEl();
  if (!el) return;
  try {
    el.muted = false;
    el.removeAttribute('muted');
    if (!el.volume || el.volume === 0) el.volume = 1;
    if (el.shadowRoot) {
      el.shadowRoot.querySelectorAll('video, audio').forEach(v => {
        v.muted = false;
        v.removeAttribute('muted');
        if (!v.volume || v.volume === 0) v.volume = 1;
      });
    }
  } catch (_) {}
}
function forceUnmuteMovi() { forceUnmuteActive(); }

function loadStreamOnActive(url, resumeAt, toastMsg) {
  const el = activeEl();
  if (!el) return;
  const targetSeek = (typeof resumeAt === 'number' && isFinite(resumeAt) && resumeAt > 0.2) ? resumeAt : 0;
  let seekApplied = targetSeek <= 0;
  showLoading();
  const applySeek = () => {
    if (seekApplied || targetSeek <= 0) return;
    try {
      const m = getMediaEl();
      const cur = Number((m && m.currentTime) || el.currentTime || 0);
      if (Math.abs(cur - targetSeek) > 1.0) {
        try { el.currentTime = targetSeek; } catch (_) {}
        try { if (m && m !== el) m.currentTime = targetSeek; } catch (_) {}
      }
      const after = Number((m && m.currentTime) || el.currentTime || 0);
      if (Math.abs(after - targetSeek) <= 1.5) seekApplied = true;
    } catch (_) {}
  };
  const onReady = () => {
    applySeek();
    forceUnmuteActive();
    setPlaybackSpeed(document.getElementById('pcSpeedSelect')?.value || 1);
    hideLoading();
    const p = el.play && el.play();
    if (p && p.then) {
      p.then(() => { setTimeout(applySeek, 120); }).catch(() => { syncPlayUI(); hideLoading(); });
    }
  };
  el.addEventListener('loadedmetadata', onReady, { once: true });
  el.addEventListener('loadeddata', applySeek, { once: true });
  el.addEventListener('canplay', applySeek, { once: true });
  el.addEventListener('playing', () => { applySeek(); seekApplied = true; }, { once: true });
  el.addEventListener('error', () => { hideLoading(); }, { once: true });
  el.src = url;
  if (typeof el.load === 'function') el.load();
  if (toastMsg) showToast(toastMsg);
}



// Hide / Show Controls (explicit Hide/Show buttons + tap to restore when hidden)
(function setupTapToggle(){
  let visible = true;
  const belowHideBtn = document.getElementById('pcHideCtrlBtn');
  const topHideBtn = document.getElementById('pcTopHideBtn');

  function syncMoviShadow(show) {
    try {
      const sr = mp && mp.shadowRoot;
      if (!sr) return;
      let st = sr.getElementById('amz-hide-controls-style');
      if (!show) {
        if (!st) {
          st = document.createElement('style');
          st.id = 'amz-hide-controls-style';
          st.textContent = '[part*="chrome"],[part*="controls"],[part*="bottom-bar"],[part*="control-bar"],[part*="progress-container"]{opacity:0!important;visibility:hidden!important;pointer-events:none!important}';
          sr.appendChild(st);
        }
      } else if (st) {
        st.remove();
      }
    } catch (_) {}
  }

  function setVisible(on) {
    visible = !!on;
    wrapper.classList.toggle('controls-hidden', !visible);
    syncMoviShadow(visible);
    if (belowHideBtn) {
      belowHideBtn.textContent = visible ? '👁 Hide' : '👁 Show';
      belowHideBtn.setAttribute('aria-pressed', String(!visible));
      belowHideBtn.classList.toggle('is-active', !visible);
    }
    if (topHideBtn) {
      topHideBtn.title = visible ? 'Hide Controls' : 'Show Controls';
      topHideBtn.setAttribute('aria-label', visible ? 'Hide Controls' : 'Show Controls');
    }
    if (!visible) {
      document.getElementById('switchPop')?.classList.remove('open');
      document.getElementById('laptopPop')?.classList.remove('open');
    }
  }

  window.togglePlayerControls = function (force) {
    const next = typeof force === 'boolean' ? force : !visible;
    setVisible(next);
    return visible;
  };

  belowHideBtn?.addEventListener('click', (e) => { e.stopPropagation(); setVisible(!visible); });
  document.getElementById('p4uShowCtrlPill')?.addEventListener('click', (e) => { e.stopPropagation(); setVisible(true); });
  topHideBtn?.addEventListener('click', (e) => { e.stopPropagation(); setVisible(!visible); });

  wrapper.addEventListener('pointerdown', () => { forceUnmuteActive(); }, { once: true, capture: true });
  mp?.addEventListener('cp-state', (e) => {
    const d = (e && e.detail) || {};
    setVisible(!(d.idle || d.locked));
  });
})();

// Play/Pause & UI Sync for Movi-Player
const centerPlayBtn = document.getElementById('centerPlayBtn');

function togglePlay() {
  const el = activeEl();
  if (!el) return;
  if (el.paused) {
    forceUnmuteActive();
    const p = el.play(); if (p && p.catch) p.catch(() => {});
  } else {
    el.pause();
  }
}
centerPlayBtn?.addEventListener('click', (e) => { e.stopPropagation(); togglePlay(); });

function syncPlayUI() {
  const el = activeEl();
  const playing = el && !el.paused && !el.ended;
  wrapper.classList.toggle('is-playing', playing);
}

[mp].forEach(el => {
  if (!el) return;
  el.addEventListener('play', () => { if (el === activeEl()) syncPlayUI(); });
  el.addEventListener('playing', () => { if (el === activeEl()) { syncPlayUI(); hideLoading(); } });
  el.addEventListener('pause', () => { if (el === activeEl()) syncPlayUI(); });
  el.addEventListener('waiting', () => { if (el === activeEl()) showLoading(); });
  el.addEventListener('canplay', () => { if (el === activeEl()) { isBuffering = false; cancelSpinShow(); } });
  el.addEventListener('canplaythrough', () => { if (el === activeEl()) { isBuffering = false; cancelSpinShow(); } });
});

// Keyboard shortcuts
window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && (document.fullscreenElement || document.webkitFullscreenElement || wrapper.classList.contains('is-pseudo-fs') || wrapper.classList.contains('is-landscape-rot'))) {
    e.preventDefault();
    e.stopPropagation();
    wrapper.classList.remove('is-landscape-rot');
    if (document.fullscreenElement || document.webkitFullscreenElement) {
      const exitFn = document.exitFullscreen || document.webkitExitFullscreen;
      try { Promise.resolve(exitFn && exitFn.call(document)).catch(() => {}); } catch (_) {}
    }
    exitPseudoFullscreen();
  }
}, true);
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && (wrapper.classList.contains('is-pseudo-fs') || wrapper.classList.contains('is-landscape-rot'))) {
    e.preventDefault();
    wrapper.classList.remove('is-landscape-rot');
    exitPseudoFullscreen();
    return;
  }
  if (e.target && /^(INPUT|TEXTAREA|SELECT)$/i.test(e.target.tagName)) return;
  if (mp && e.target !== mp && !mp.contains(e.target) && typeof mp._handleKey === 'function') {
    mp._handleKey(e);
  }
});

// Top & Bottom Action Buttons
const swBtn = document.getElementById('pcSwitchBtn');
const topSwBtn = document.getElementById('pcTopSwitchBtn');
const swPop = document.getElementById('switchPop');
const swList = document.getElementById('switchPopList');
const lpBtn = document.getElementById('pcLaptopBtn');
const lpPop = document.getElementById('laptopPop');
const lpList = document.getElementById('laptopPopList');

function renderSwitchMenu() {
  if (!swList) return;
  swList.innerHTML = '';
  const g = WATCH_GROUPS[GROUP_INDEX];
  const btns = (g && Array.isArray(g.buttons)) ? g.buttons : [];
  btns.forEach((b, i) => {
    const el = document.createElement('button');
    el.type = 'button';
    if (i === BUTTON_INDEX) el.className = 'active-opt';
    el.textContent = (b.name || ('Source ' + (i + 1))) + (i === BUTTON_INDEX ? ' ✓' : '');
    el.onclick = (e) => {
      e.stopPropagation();
      swPop.classList.remove('open');
      if (i !== BUTTON_INDEX) goToGroupButton(GROUP_INDEX, i);
    };
    swList.appendChild(el);
  });

  const swDecBtn = document.createElement('button');
  swDecBtn.type = 'button';
  const isSwActive = !!(mp && mp.hasAttribute('sw'));
  if (isSwActive) swDecBtn.className = 'active-opt';
  swDecBtn.textContent = isSwActive ? '⚡ Software Decode Active ✓' : '⚡ Force Software Decode';
  swDecBtn.onclick = (e) => {
    e.stopPropagation();
    swPop.classList.remove('open');
    if (!mp) return;
    const nextSw = !mp.hasAttribute('sw');
    if (nextSw) { mp.setAttribute('sw', ''); triedSoftDecode = true; }
    else { mp.removeAttribute('sw'); triedSoftDecode = false; }
    stallRetries = 0; recoveryInFlight = false; clearStallWatch();
    loadStreamOnActive(usedBackendFallback ? BACKEND_STREAM_URL : STREAM_URL, null, nextSw ? 'Switched to HITLER YT software decoding…' : 'Switched to hardware decoding…');
    renderSwitchMenu();
  };
  swList.appendChild(swDecBtn);
  const reloadBtn = document.createElement('button');
  reloadBtn.type = 'button';
  reloadBtn.textContent = '↻ Reload HITLER YT Player';
  reloadBtn.onclick = (e) => {
    e.stopPropagation();
    swPop.classList.remove('open');
    stallRetries = 0; recoveryInFlight = false; clearStallWatch();
    loadStreamOnActive(STREAM_URL, null, 'Reloading HITLER YT Player…');
  };
  swList.appendChild(reloadBtn);
}

function toggleSwitchPop(e) {
  e.stopPropagation();
  lpPop?.classList.remove('open');
  if (wrapper.classList.contains('controls-hidden') && typeof window.togglePlayerControls === 'function') {
    window.togglePlayerControls(true);
  }
  renderSwitchMenu();
  swPop?.classList.toggle('open');
}
swPop?.addEventListener('click', (e) => e.stopPropagation());
lpPop?.addEventListener('click', (e) => e.stopPropagation());
swBtn?.addEventListener('click', toggleSwitchPop);
topSwBtn?.addEventListener('click', toggleSwitchPop);
renderSwitchMenu();

function androidIntent(url, pkg, mime) {
  try {
    const u = new URL(url, window.location.origin);
    const fb = 'https://play.google.com/store/apps/details?id=' + encodeURIComponent(pkg);
    return \`intent://\${u.host}\${u.pathname}\${u.search}#Intent;scheme=\${u.protocol.replace(':','')};action=android.intent.action.VIEW;type=\${mime||'video/*'};package=\${pkg};S.title=\${encodeURIComponent(FILE_NAME || 'Video')};S.browser_fallback_url=\${encodeURIComponent(fb)};end\`;
  } catch (_) { return url; }
}

function copyTextSafe(text, msg) {
  const val = String(text || '');
  if (!val) return;
  const fallback = () => {
    try {
      const ta = document.createElement('textarea');
      ta.value = val;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, val.length);
      document.execCommand('copy');
      ta.remove();
      showToast(msg || 'Copied!');
    } catch (_) {
      showToast('Copy failed — long press URL to copy');
    }
  };
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    navigator.clipboard.writeText(val).then(() => showToast(msg || 'Copied!')).catch(fallback);
  } else {
    fallback();
  }
}

function initExternalPlayers(){
  if (lpList) lpList.innerHTML = '';
  const _seg = document.getElementById('sideExtGrid');
  if (_seg) _seg.innerHTML = '';
  const ua = navigator.userAgent || '';
  const isAndroid = /Android/i.test(ua);
  const isIOS = /iPhone|iPad|iPod/i.test(ua);
  const encodedUrl = encodeURIComponent(EXTERNAL_STREAM_URL);
  const tg = window.Telegram && window.Telegram.WebApp;
  const inTgMiniApp = !!(tg && tg.initData && String(tg.initData).length > 0);
  const players = [];

  if (isAndroid) {
    players.push(
      ['vlc', 'VLC', androidIntent(EXTERNAL_STREAM_URL, 'org.videolan.vlc', INTENT_MIME)],
      ['mx', 'MX Player', androidIntent(EXTERNAL_STREAM_URL, 'com.mxtech.videoplayer.ad', INTENT_MIME)],
      ['mxpro', 'MX Player Pro', androidIntent(EXTERNAL_STREAM_URL, 'com.mxtech.videoplayer.pro', INTENT_MIME)],
      ['playit', 'PLAYit', androidIntent(EXTERNAL_STREAM_URL, 'com.playit.videoplayer', INTENT_MIME)],
      ['nplayer', 'nPlayer', androidIntent(EXTERNAL_STREAM_URL, 'com.newin.nplayer.pro', INTENT_MIME)],
      ['mpv', 'MPV', androidIntent(EXTERNAL_STREAM_URL, 'is.xyz.mpv', INTENT_MIME)]
    );
  } else if (isIOS) {
    players.push(
      ['vlc', 'VLC (iOS)', 'vlc-x-callback://x-callback-url/stream?url=' + encodedUrl],
      ['outplayer', 'Outplayer', 'outplayer://' + EXTERNAL_STREAM_URL],
      ['nplayer', 'nPlayer', 'nplayer-' + EXTERNAL_STREAM_URL],
      ['infuse', 'Infuse', 'infuse://x-callback-url/play?url=' + encodedUrl]
    );
  } else {
    players.push(
      ['vlc', 'VLC Desktop', 'vlc://' + EXTERNAL_STREAM_URL],
      ['mpv', 'MPV Player', 'mpv://' + EXTERNAL_STREAM_URL],
      ['potplayer', 'PotPlayer', 'potplayer://' + EXTERNAL_STREAM_URL],
      ['iina', 'IINA (Mac)', 'iina://weblink?url=' + encodedUrl]
    );
  }

  function addExtItem(label, href, onClick) {
    const a = document.createElement('a');
    a.href = href || '#'; a.textContent = label;
    if (onClick) a.onclick = (e) => { e.preventDefault(); onClick(); };
    lpList?.appendChild(a);

    const b = document.createElement('a');
    b.className = 'ext-btn'; b.href = href || '#'; b.textContent = label;
    if (onClick) b.onclick = (e) => { e.preventDefault(); onClick(); };
    document.getElementById('sideExtGrid')?.appendChild(b);
  }

  players.forEach(([id, label, href]) => {
    if (inTgMiniApp && typeof tg.openLink === 'function') {
      const extLaunchUrl = PLAY_ORIGIN + '/watch/' + encodeURIComponent(SHORT_CODE)
        + '?ext=' + encodeURIComponent(id)
        + (TITLE_SLUG ? '&title=' + encodeURIComponent(TITLE_SLUG) : '')
        + '&g=' + encodeURIComponent(String(GROUP_INDEX))
        + '&b=' + encodeURIComponent(String(BUTTON_INDEX));
      addExtItem(label, extLaunchUrl, () => {
        lpPop?.classList.remove('open');
        tg.openLink(extLaunchUrl, { try_instant_view: false });
      });
    } else {
      addExtItem(label, href);
    }
  });

  addExtItem('Download .M3U', PLAY_ORIGIN + '/api/m3u/' + encodeURIComponent(SHORT_CODE), () => {
    lpPop?.classList.remove('open');
    if (inTgMiniApp && typeof tg.openLink === 'function') {
      tg.openLink(PLAY_ORIGIN + '/api/m3u/' + encodeURIComponent(SHORT_CODE), { try_instant_view: false });
      showToast('Opening .M3U download in browser…');
      return;
    }
    const m3u = '#EXTM3U\n#EXTINF:-1,' + (FILE_NAME || 'Stream') + '\n' + EXTERNAL_STREAM_URL + '\n';
    const blob = new Blob([m3u], { type: 'audio/x-mpegurl' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = (FILE_NAME || 'stream').replace(/\.[^/.]+$/, '') + '.m3u';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    showToast('M3U playlist downloaded — open with VLC/MPV');
  });
  addExtItem('Copy Stream URL', '#copy', () => {
    lpPop?.classList.remove('open');
    copyTextSafe(EXTERNAL_STREAM_URL, 'External Stream URL copied!');
  });

  // If opened in system browser via ?ext=<playerId>, auto-launch & show direct tap button
  try {
    const extId = new URLSearchParams(window.location.search).get('ext');
    if (extId) {
      const match = players.find(p => p[0] === extId);
      if (match) {
        const [, pLabel, pHref] = match;
        const bar = document.createElement('div');
        bar.style.cssText = 'margin:12px 0;padding:14px 16px;border-radius:14px;background:linear-gradient(135deg,rgba(59,130,246,.22),rgba(139,92,246,.2));border:1px solid rgba(59,130,246,.45);display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap';
        const txt = document.createElement('div');
        txt.innerHTML = '<strong>Opening in ' + pLabel + '…</strong><div style="font-size:12px;color:#cbd5e1">Tap the button if your player did not open automatically.</div>';
        const btn = document.createElement('a');
        btn.href = pHref;
        btn.className = 'btn btn-accent';
        btn.textContent = '🚀 Launch ' + pLabel;
        bar.append(txt, btn);
        wrapper?.parentNode?.insertBefore(bar, wrapper);
        setTimeout(() => { try { window.location.href = pHref; } catch (_) {} }, 150);
      }
    }
  } catch (_) {}
})();

lpBtn?.addEventListener('click', (e) => {
  e.stopPropagation();
  swPop?.classList.remove('open');
  lpPop?.classList.toggle('open');
});

document.getElementById('pcDownloadBtn')?.addEventListener('click', (e) => {
  e.stopPropagation();
  const tg = window.Telegram && window.Telegram.WebApp;
  if (tg && tg.initData && typeof tg.openLink === 'function') {
    tg.openLink(new URL(DL_URL, window.location.origin).toString(), { try_instant_view: false });
    showToast(DOWNLOADS_ENABLED ? 'Opening download in browser…' : 'Opening Telegram bot…');
    return;
  }
  const a = document.createElement('a'); a.href = DL_URL;
  if (DOWNLOADS_ENABLED) a.setAttribute('download', ''); else a.target = '_blank';
  a.rel = 'noopener'; document.body.appendChild(a); a.click(); a.remove();
  showToast(DOWNLOADS_ENABLED ? 'Download started' : 'Opening Telegram bot…');
});
document.getElementById('infoDlBtn')?.addEventListener('click', (e) => {
  const tg = window.Telegram && window.Telegram.WebApp;
  if (tg && tg.initData && typeof tg.openLink === 'function') {
    e.preventDefault();
    tg.openLink(new URL(DL_URL, window.location.origin).toString(), { try_instant_view: false });
    showToast('Opening download in browser…');
  }
});

document.getElementById('pcFitBtn')?.addEventListener('click', (e) => {
  e.stopPropagation();
  const el = activeEl();
  if (!el) return;
  const cover = el.classList.toggle('player-fit-cover');
  el.classList.toggle('player-fit-contain', !cover);
  try {
    el.style.objectFit = cover ? 'cover' : 'contain';
    el.shadowRoot?.querySelectorAll('video, canvas').forEach(v => { v.style.setProperty('object-fit', cover ? 'cover' : 'contain', 'important'); });
  } catch (_) {}
  showToast(cover ? 'Fill mode' : 'Fit mode');
});

document.getElementById('pcRetryBtn')?.addEventListener('click', (e) => {
  e.stopPropagation();
  stallRetries = 0;
  recoveryInFlight = false;
  clearStallWatch();
  if (!customElements.get('custom-player')) {
    try {
      const params = new URLSearchParams(location.search);
      const explicitB = params.get('b');
      const pref = getAppDefaultQuality();
      if ((!explicitB || explicitB === '0') && pref && pref !== 'auto' && WATCH_GROUPS[GROUP_INDEX]) {
        const btns = WATCH_GROUPS[GROUP_INDEX].buttons || [];
        const matchIdx = matchQualityIdx(btns, pref);
        if (matchIdx >= 0 && matchIdx !== BUTTON_INDEX) {
          setTimeout(() => goToGroupButton(GROUP_INDEX, matchIdx), 80);
        }
      }
    } catch (_) {}
    if (typeof window.__bootMoviPlayer === 'function') window.__bootMoviPlayer();
    else showToast('Player is still loading — please wait a moment');
    return;
  }
  const url = STREAM_URL;
  loadStreamOnActive(url, null, 'Retrying stream…');
});

document.getElementById('pcShareBtn')?.addEventListener('click', (e) => {
  e.stopPropagation();
  const tg = window.Telegram && window.Telegram.WebApp;
  if (tg && tg.initData && typeof tg.openTelegramLink === 'function') {
    tg.openTelegramLink('https://t.me/share/url?url=' + encodeURIComponent(location.href) + '&text=' + encodeURIComponent(document.title || 'Watch'));
    return;
  }
  if (navigator.share) {
    navigator.share({ title: document.title, url: location.href }).catch((err) => {
      if (err && err.name === 'AbortError') return;
      copyTextSafe(location.href, 'Link copied!');
    });
  } else {
    copyTextSafe(location.href, 'Link copied!');
  }
});

// Fullscreen with safe Promise handling + CSS pseudo-fullscreen fallback
const topFsBtn = document.getElementById('pcTopFsBtn');
const topFsIcon = document.getElementById('topFsIcon');

function isFullscreenActive() {
  return !!(document.fullscreenElement || document.webkitFullscreenElement || wrapper.classList.contains('is-pseudo-fs'));
}
function syncFullscreenUI() {
  const isFull = isFullscreenActive();
  const path = isFull
    ? '<path d="M9 4v5H4M15 4v5h5M20 15h-5v5M4 15h5v5"/>'
    : '<path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/>';
  if (topFsIcon) topFsIcon.innerHTML = path;
  if (topFsBtn) topFsBtn.title = isFull ? 'Exit Fullscreen' : 'Fullscreen';
}
function enterPseudoFullscreen() {
  wrapper.classList.add('is-pseudo-fs');
  document.body.classList.add('p4u-fs-lock');
  try {
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData) {
      if (typeof tg.requestFullscreen === 'function') tg.requestFullscreen();
      else if (typeof tg.expand === 'function') tg.expand();
    }
  } catch (_) {}
  syncFullscreenUI();
}
function exitPseudoFullscreen() {
  wrapper.classList.remove('is-pseudo-fs');
  document.body.classList.remove('p4u-fs-lock');
  try {
    const tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData && typeof tg.exitFullscreen === 'function') tg.exitFullscreen();
  } catch (_) {}
  syncFullscreenUI();
}
function toggleFullscreen() {
  const tg = window.Telegram && window.Telegram.WebApp;
  if (tg && tg.initData) {
    if (wrapper.classList.contains('is-pseudo-fs')) exitPseudoFullscreen();
    else enterPseudoFullscreen();
    return;
  }
  const nativeActive = document.fullscreenElement || document.webkitFullscreenElement;
  if (nativeActive) {
    const exitFn = document.exitFullscreen || document.webkitExitFullscreen;
    try {
      Promise.resolve(exitFn && exitFn.call(document)).catch(() => exitPseudoFullscreen());
    } catch (_) {
      exitPseudoFullscreen();
    }
    return;
  }
  if (wrapper.classList.contains('is-pseudo-fs')) {
    exitPseudoFullscreen();
    return;
  }
  const reqFn = wrapper.requestFullscreen || wrapper.webkitRequestFullscreen;
  if (reqFn) {
    const fsTimeout = setTimeout(() => {
      if (!document.fullscreenElement && !document.webkitFullscreenElement) {
        enterPseudoFullscreen();
      }
    }, 250);
    try {
      Promise.resolve(reqFn.call(wrapper)).then(() => {
        clearTimeout(fsTimeout);
        if (!document.fullscreenElement && !document.webkitFullscreenElement) {
          enterPseudoFullscreen();
        }
      }).catch(() => {
        clearTimeout(fsTimeout);
        enterPseudoFullscreen();
      });
    } catch (_) {
      clearTimeout(fsTimeout);
      enterPseudoFullscreen();
    }
  } else {
    enterPseudoFullscreen();
  }
}
topFsBtn?.addEventListener('click', (e) => { e.stopPropagation(); toggleFullscreen(); });
document.addEventListener('fullscreenchange', syncFullscreenUI);
document.addEventListener('webkitfullscreenchange', syncFullscreenUI);

// Prev / Next Episode
const prevBtn = document.getElementById('prevGroupBtn');
const nextBtn = document.getElementById('nextGroupBtn');
if (WATCH_GROUPS.length) {
  if (prevBtn) { prevBtn.disabled = GROUP_INDEX <= 0; prevBtn.onclick = () => { if (GROUP_INDEX > 0) goToGroupButton(GROUP_INDEX - 1, preferredButtonForGroup(GROUP_INDEX - 1)); }; }
  if (nextBtn) { nextBtn.disabled = GROUP_INDEX >= WATCH_GROUPS.length - 1; nextBtn.onclick = () => { if (GROUP_INDEX < WATCH_GROUPS.length - 1) goToGroupButton(GROUP_INDEX + 1, preferredButtonForGroup(GROUP_INDEX + 1)); }; }
}

// Episodes scroll button (exits fullscreen first if active)
document.getElementById('episodesDrawerBtn')?.addEventListener('click', (e) => {
  e.stopPropagation();
  if (isFullscreenActive()) toggleFullscreen();
  setTimeout(() => {
    document.getElementById('sideEpsCard')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }, 80);
});
document.addEventListener('click', (e) => {
  const t = e.target;
  if (t?.closest && (t.closest('.p4u-pop') || t.closest('#pcSwitchBtn') || t.closest('#pcTopSwitchBtn') || t.closest('#pcLaptopBtn'))) return;
  swPop?.classList.remove('open');
  lpPop?.classList.remove('open');
});

(function initEpisodesSidePanel(){
  const list = document.getElementById('sideEpList');
  const seasonSelect = document.getElementById('seasonFilter');
  const search = document.getElementById('episodeSearch');
  const count = document.getElementById('episodeCount');
  const seasonBar = document.getElementById('sideSeasonBar');
  const card = document.getElementById('sideEpsCard');
  if (!list || !Array.isArray(WATCH_GROUPS) || WATCH_GROUPS.length === 0) {
    if (card) card.style.display = 'none';
    return;
  }
  if (card) card.style.display = '';
  function parseEp(name) {
    const t = String(name || '').replace(/[._]+/g, ' ').trim();
    let m = t.match(/S0*([0-9]{1,3})[ -]*E(?:p|pisode)?[ ]*0*([0-9]{1,4})/i);
    if (m) return { s: Number(m[1]), e: Number(m[2]) };
    m = t.match(/0*([0-9]{1,3})[ ]*[xX][ ]*0*([0-9]{1,4})/);
    if (m) return { s: Number(m[1]), e: Number(m[2]) };
    m = t.match(/Season[ ]*0*([0-9]{1,3})[ -]*(?:Episode|Ep|E)[ ]*0*([0-9]{1,4})/i);
    if (m) return { s: Number(m[1]), e: Number(m[2]) };
    if (/Season[ ]*0*[0-9]{1,3}/i.test(t) && !/(?:Episode|Ep|E)[ ]*0*[0-9]{1,4}/i.test(t)) return null;
    m = t.match(/(?:Episode|Ep)[ ]*0*([0-9]{1,4})/i);
    if (m) return { s: 1, e: Number(m[1]) };
    return null;
  }
  const parsedRows = [], extraRows = [], mergedRows = [];
  WATCH_GROUPS.forEach((g, idx) => {
    if (g && g.merged) {
      mergedRows.push({ g, idx, p: null });
      return;
    }
    const p = parseEp(g && g.name);
    if (p && Number.isFinite(p.s) && p.s > 0 && Number.isFinite(p.e) && p.e > 0) parsedRows.push({ g, idx, p });
    else extraRows.push({ g, idx, p: null });
  });
  parsedRows.sort((a, b) => a.p.s - b.p.s || a.p.e - b.p.e || a.idx - b.idx);
  const seasons = [...new Set(parsedRows.map(r => r.p.s))].sort((a, b) => a - b);
  const useSeasons = seasons.length > 0;
  const curRow = parsedRows.find(r => r.idx === GROUP_INDEX);
  const curMergedRow = mergedRows.find(r => r.idx === GROUP_INDEX);
  let selected = curMergedRow
    ? 'merged'
    : (useSeasons
      ? ((extraRows.length > 0 && !curRow) ? 'all' : (curRow ? String(curRow.p.s) : String(seasons[0])))
      : (mergedRows.length > 0 && extraRows.length === 0 ? 'merged' : (mergedRows.length > 0 && extraRows.length > 0 ? 'all' : 'extra')));

  if (seasonSelect) {
    seasonSelect.innerHTML = '';
    if (useSeasons || (extraRows.length > 0 && mergedRows.length > 0)) {
      const allOpt = document.createElement('option'); allOpt.value = 'all'; allOpt.textContent = useSeasons ? 'All Seasons' : 'All'; seasonSelect.appendChild(allOpt);
    }
    if (useSeasons) {
      seasons.forEach(s => {
        const o = document.createElement('option'); o.value = String(s);
        const n = parsedRows.filter(r => r.p.s === s).length;
        o.textContent = 'Season ' + s + ' (' + n + ' eps)';
        seasonSelect.appendChild(o);
      });
    }
    if (extraRows.length) {
      const o = document.createElement('option'); o.value = 'extra';
      o.textContent = useSeasons ? ('EXTRA (' + extraRows.length + ' groups)') : ('All Groups (' + extraRows.length + ')');
      seasonSelect.appendChild(o);
    }
    if (mergedRows.length) {
      const o = document.createElement('option'); o.value = 'merged';
      o.textContent = 'MERGED (' + mergedRows.length + ')';
      seasonSelect.appendChild(o);
    }
  }

  function setSeasonUI(val) {
    selected = val;
    if (seasonSelect) seasonSelect.value = val;
    if (seasonBar) seasonBar.querySelectorAll('button').forEach(b => b.classList.toggle('active', b.dataset.season === val));
  }

  if (seasonBar) {
    seasonBar.innerHTML = '';
    if ((useSeasons && (seasons.length > 1 || extraRows.length > 0 || mergedRows.length > 0)) || (extraRows.length > 0 && mergedRows.length > 0)) {
      const ab = document.createElement('button'); ab.type = 'button'; ab.dataset.season = 'all';
      ab.textContent = 'All (' + (parsedRows.length + extraRows.length + mergedRows.length) + ')';
      ab.onclick = () => { setSeasonUI('all'); render(); };
      seasonBar.appendChild(ab);
    }
    if (useSeasons) {
      seasons.forEach(s => {
        const n = parsedRows.filter(r => r.p.s === s).length;
        const b = document.createElement('button'); b.type = 'button'; b.dataset.season = String(s);
        b.textContent = 'S' + s + ' (' + n + ')';
        b.onclick = () => { setSeasonUI(String(s)); render(); };
        seasonBar.appendChild(b);
      });
    }
    if (extraRows.length) {
      const b = document.createElement('button'); b.type = 'button'; b.dataset.season = 'extra';
      b.textContent = useSeasons ? ('EXTRA (' + extraRows.length + ')') : ('Groups (' + extraRows.length + ')');
      b.onclick = () => { setSeasonUI('extra'); render(); };
      seasonBar.appendChild(b);
    }
    if (mergedRows.length) {
      const b = document.createElement('button'); b.type = 'button'; b.dataset.season = 'merged';
      b.textContent = 'MERGED (' + mergedRows.length + ')';
      b.onclick = () => { setSeasonUI('merged'); render(); };
      seasonBar.appendChild(b);
    }
  }
  setSeasonUI(selected);

  function render() {
    const q = (search?.value || '').trim().toLowerCase();
    let rows = selected === 'merged' ? mergedRows : (selected === 'extra' ? extraRows : (selected === 'all' ? parsedRows.concat(extraRows, mergedRows) : parsedRows.filter(r => String(r.p.s) === selected)));
    if (q) rows = rows.filter(r => String(r.g.name || '').toLowerCase().includes(q));
    list.innerHTML = '';
    rows.forEach(r => {
      const a = document.createElement('a');
      a.className = 'side-ep-btn' + (r.idx === GROUP_INDEX ? ' active' : '');
      a.dataset.gidx = String(r.idx);
      a.href = watchHrefFor(r.idx, preferredButtonForGroup(r.idx)) || '#';
      a.onclick = (e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        goToGroupButton(r.idx, preferredButtonForGroup(r.idx));
      };
      const tag = document.createElement('span'); tag.className = 'ep-tag';
      tag.textContent = r.p ? ('S' + String(r.p.s).padStart(2,'0') + ' · EP ' + String(r.p.e).padStart(2,'0')) : (r.g && r.g.tag ? ('#' + r.g.tag) : 'EXTRA');
      const nm = document.createElement('span'); nm.className = 'ep-name';
      nm.textContent = r.g.name || ('Group ' + (r.idx + 1));
      a.append(tag, nm);
      list.appendChild(a);
    });
    if (count) count.textContent = rows.length + ' ' + (selected === 'merged' ? 'merged part' : (selected === 'extra' ? 'group' : 'episode')) + (rows.length === 1 ? '' : 's');
  }
  const expandBtn = document.getElementById('sideEpsExpandBtn');
  if (expandBtn && card) {
    expandBtn.onclick = () => {
      const exp = card.classList.toggle('is-expanded');
      expandBtn.textContent = exp ? '⤡ Collapse' : '⤢ Expand';
    };
  }
  search?.addEventListener('input', render);
  if (seasonSelect) seasonSelect.onchange = () => { setSeasonUI(seasonSelect.value || 'all'); render(); };
  render();

  // Get Full Season / Extra / All in FileStore Bot
  function renderWatchBundleButtons(){
    const curEpRow = parsedRows.find(r => r.idx === GROUP_INDEX);
    if (!FILESTORE_BOT || !TITLE_SLUG) return;
    let bar = document.getElementById('sideBundleBar');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'sideBundleBar';
      bar.style.cssText = 'display:flex;flex-wrap:wrap;gap:8px;margin:8px 0 10px';
      const epListEl = document.getElementById('sideEpList');
      if (epListEl && epListEl.parentNode) epListEl.parentNode.insertBefore(bar, epListEl);
    }
    if (!bar) return;

    function collectQualitiesForScope(scope, seasonNum) {
      const qs = [];
      const seen = new Set();
      WATCH_GROUPS.forEach((g) => {
        const p = parseEp(g && g.name);
        const gs = (p && p.s) ? p.s : null;
        if (scope === 'season' && seasonNum != null && gs !== seasonNum) return;
        if (scope === 'extra' && gs !== null) return;
        (Array.isArray(g && g.buttons) ? g.buttons : []).forEach((b) => {
          const nm = String((b && (b.name || b.text)) || '').trim();
          if (nm && !seen.has(nm.toLowerCase())) { seen.add(nm.toLowerCase()); qs.push(nm); }
        });
      });
      return qs;
    }

    async function openFsBundle(scope, seasonNum, btnEl, qualityOverride) {
      const quals = qualityOverride === undefined ? collectQualitiesForScope(scope, seasonNum) : [];
      if (qualityOverride === undefined && quals.length > 1) {
        let qPop = document.getElementById('fsQualityPickerBar');
        if (!qPop) {
          qPop = document.createElement('div');
          qPop.id = 'fsQualityPickerBar';
          qPop.style.cssText = 'display:flex;flex-wrap:wrap;gap:6px;align-items:center;padding:8px 10px;border-radius:10px;background:rgba(15,23,42,.92);border:1px solid rgba(59,130,246,.35);width:100%';
          bar.appendChild(qPop);
        }
        qPop.innerHTML = '<span style="font-size:11px;font-weight:700;color:#cbd5e1;margin-right:4px">Select quality:</span>';
        quals.forEach((qn) => {
          const qb = document.createElement('button');
          qb.type = 'button';
          qb.className = 'p4u-up-btn';
          qb.style.cssText = 'background:linear-gradient(135deg,#16a34a,#15803d);color:#fff;border-color:transparent;font-weight:800;font-size:11.5px;padding:5px 10px';
          qb.textContent = '⚡ ' + qn;
          qb.onclick = () => openFsBundle(scope, seasonNum, qb, qn);
          qPop.appendChild(qb);
        });
        const browseBtn = document.createElement('button');
        browseBtn.type = 'button';
        browseBtn.className = 'p4u-up-btn';
        browseBtn.style.cssText = 'background:linear-gradient(135deg,#2563eb,#1d4ed8);color:#fff;border-color:transparent;font-weight:800;font-size:11.5px;padding:5px 10px';
        browseBtn.textContent = '📂 Browse All';
        browseBtn.onclick = () => openFsBundle(scope, seasonNum, browseBtn, '');
        qPop.appendChild(browseBtn);
        return;
      }
      const origTxt = btnEl.textContent;
      btnEl.disabled = true;
      btnEl.textContent = '⏳ Opening…';
      try {
        const r = await fetch('/api/filestore/bundle', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ slug: TITLE_SLUG, scope, season: seasonNum, quality: qualityOverride || '' }),
        });
        const d = await r.json();
        if (!r.ok || !d || !d.url) throw new Error((d && d.detail) || 'Could not open FileStore bundle');
        const tg = window.Telegram && window.Telegram.WebApp;
        if (tg && tg.initData && typeof tg.openTelegramLink === 'function') {
          tg.openTelegramLink(d.url);
        } else {
          window.open(d.url, '_blank', 'noopener');
        }
      } catch (err) {
        showToast((err && err.message) || 'FileStore bundle unavailable');
      } finally {
        btnEl.disabled = false;
        btnEl.textContent = origTxt;
      }
    }

    function mkBundleBtn(label, scope, seasonNum, bg) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'p4u-up-btn';
      b.style.cssText = 'background:' + bg + ';color:#fff;border-color:transparent;font-weight:800;font-size:12px;padding:7px 12px';
      b.textContent = label;
      b.onclick = () => openFsBundle(scope, seasonNum, b);
      return b;
    }

    bar.innerHTML = '';
    if (curEpRow && curEpRow.p && curEpRow.p.s) {
      const sn = curEpRow.p.s;
      bar.appendChild(mkBundleBtn('📦 Get Full Season ' + sn, 'season', sn, 'linear-gradient(135deg,#16a34a,#15803d)'));
    } else if (extraRows.length) {
      bar.appendChild(mkBundleBtn('📦 Get Full Extra', 'extra', null, 'linear-gradient(135deg,#16a34a,#15803d)'));
    }
    if (useSeasons && extraRows.length && curEpRow && curEpRow.p) {
      bar.appendChild(mkBundleBtn('📦 Get Full Extra', 'extra', null, 'linear-gradient(135deg,#0284c7,#1d4ed8)'));
    }
    if (WATCH_GROUPS.length > 1) {
      bar.appendChild(mkBundleBtn('📦 Get All (' + WATCH_GROUPS.length + ')', 'all', null, 'linear-gradient(135deg,#dc2626,#2563eb)'));
    }
  }
  window.__refreshWatchBundleButtons = renderWatchBundleButtons;
  renderWatchBundleButtons();

})();


// Strict Movi-Player v0.4.1 Only — Buffering & Software-Decode Recovery (No Fallback Engines)
let stallRetries = 0, lastProgressAt = Date.now(), lastTimeVal = -1, recoveryInFlight = false, stallTimer = null, usedBackendFallback = false, isBuffering = false, triedSoftDecode = false;
let BACKEND_STREAM_URL = PROXY_STREAM_URL;
let RESUME_KEY = 'ddstream:pos:' + SHORT_CODE;
let pendingResume = 0;
try { pendingResume = parseFloat(localStorage.getItem(RESUME_KEY)) || 0; } catch (_) {}

(function rebrandPlayerShadow(){
  const brand = 'HITLER YT';
  const scrub = () => {
    try {
      const sr = mp && mp.shadowRoot;
      if (!sr) return;
      const w = document.createTreeWalker(sr, NodeFilter.SHOW_TEXT, null);
      let n;
      while ((n = w.nextNode())) {
        if (n.nodeValue && /movi[-\s]?player/i.test(n.nodeValue)) {
          n.nodeValue = n.nodeValue.replace(/movi[-\s]?player/gi, brand + ' Player');
        }
      }
    } catch (_) {}
  };
  setInterval(scrub, 800);
  const attachObs = setInterval(() => {
    try {
      const sr = mp && mp.shadowRoot;
      if (!sr) return;
      clearInterval(attachObs);
      scrub();
      new MutationObserver(scrub).observe(sr, { childList: true, subtree: true, characterData: true });
    } catch (_) {}
  }, 250);
})();

function forceMoviSoftwareAttributeReload() {
  if (!mp) return false;
  if (!mp.hasAttribute('sw')) mp.setAttribute('sw', '');
  triedSoftDecode = true;
  try { if (typeof renderSwitchMenu === 'function') renderSwitchMenu(); } catch (_) {}
  const activeUrl = (usedBackendFallback && BACKEND_STREAM_URL) ? BACKEND_STREAM_URL : STREAM_URL;
  showToast('Using HITLER YT software decoding…');
  recoverStream(activeUrl);
  return true;
}

function tryMoviSoftwareDecode(fromErrorEvent) {
  if (triedSoftDecode) return false;
  try {
    const sr = mp && mp.shadowRoot;
    const txt = (sr && sr.textContent) || '';
    const hasUnsupported = /format unsupported|codec unsupported|not supported|unsupported|cannot decode|decode error/i.test(txt);
    if (!hasUnsupported && !fromErrorEvent) return false;
    if (sr) {
      const btns = Array.from(sr.querySelectorAll('button'));
      const softBtn = btns.find(b => /software|decode/i.test(b.textContent || ''));
      if (softBtn) {
        triedSoftDecode = true;
        if (!mp.hasAttribute('sw')) mp.setAttribute('sw', '');
        try { if (typeof renderSwitchMenu === 'function') renderSwitchMenu(); } catch (_) {}
        showToast('Using HITLER YT software decoding…');
        softBtn.click();
        setTimeout(() => {
          try {
            const txt2 = (mp && mp.shadowRoot && mp.shadowRoot.textContent) || '';
            if (/format unsupported|codec unsupported|not supported|cannot decode/i.test(txt2) && !recoveryInFlight) {
              forceMoviSoftwareAttributeReload();
            }
          } catch (_) {}
        }, 1200);
        return true;
      }
    }
    if (hasUnsupported || (fromErrorEvent && mp && !mp.hasAttribute('sw'))) {
      return forceMoviSoftwareAttributeReload();
    }
  } catch (_) {}
  return false;
}
setInterval(() => {
  if (!triedSoftDecode && !recoveryInFlight) tryMoviSoftwareDecode(false);
}, 600);

function savePosition() {
  try {
    const el = activeEl();
    const t = Number(el && el.currentTime);
    if (t && isFinite(t) && t > 2) localStorage.setItem(RESUME_KEY, String(t));
  } catch (_) {}
}
setInterval(savePosition, 3000);
window.addEventListener('beforeunload', savePosition);

let waitSpinTimer = null;
function scheduleSpinShow() {
  clearTimeout(waitSpinTimer);
  waitSpinTimer = setTimeout(() => { if (isBuffering) showLoading(); }, 350);
}
function cancelSpinShow() {
  clearTimeout(waitSpinTimer);
  waitSpinTimer = null;
  hideLoading();
}
function clearStallWatch() { if (stallTimer) { clearTimeout(stallTimer); stallTimer = null; } }
function scheduleStallRecovery() {
  clearStallWatch();
}

function recoverStream(url) {
  const el = activeEl();
  if (!el || recoveryInFlight) return;
  recoveryInFlight = true;
  const t = Number(el.currentTime) || 0;
  const savedVol = el.volume != null ? Number(el.volume) : 1;
  const savedMuted = !!el.muted;
  const savedBright = el._brightness != null ? Number(el._brightness) : 1;
  const savedRate = Number(el._desiredRate || window.__currentSpeed || el.playbackRate || 1) || 1;
  const savedSub = el._activeSubIdx;
  const savedSubDelay = Number(el._subDelay || 0);
  let seekDone = t <= 1;
  showLoading();
  try {
    el.src = url;
    if (typeof el.load === 'function') el.load();
    const applyState = () => {
      try {
        el.muted = savedMuted;
        if (savedVol > 0) el.volume = savedVol;
        if (el._video) el._video.style.filter = 'brightness(' + savedBright.toFixed(2) + ')';
        el._brightness = savedBright;
        el.playbackRate = savedRate;
        setPlaybackSpeed(savedRate);
        if (typeof el._syncBarUI === 'function') el._syncBarUI();
      } catch (_) {}
    };
    const applyT = () => {
      if (seekDone || t <= 1) return;
      try {
        if (Math.abs((Number(el.currentTime) || 0) - t) > 1.2) el.currentTime = t;
        else seekDone = true;
      } catch (_) {}
    };
    const restore = () => {
      recoveryInFlight = false;
      applyT();
      applyState();
      if (savedSub != null && typeof el.setSubtitleTrack === 'function') {
        el._subDelay = savedSubDelay;
        el.setSubtitleTrack(savedSub);
      }
      (typeof el.play === 'function' ? el.play() : null)?.catch(() => { syncPlayUI(); cancelSpinShow(); });
    };
    el.addEventListener('loadedmetadata', restore, { once: true });
    el.addEventListener('canplay', () => { applyT(); applyState(); cancelSpinShow(); }, { once: true });
    setTimeout(() => { if (recoveryInFlight) { recoveryInFlight = false; applyState(); cancelSpinShow(); } }, 3000);
  } catch (_) {
    recoveryInFlight = false;
    cancelSpinShow();
  }
}

[mp].forEach(el => {
  if (!el) return;
  el.addEventListener('timeupdate', () => { if (el === activeEl()) { const ct = Number(el.currentTime) || 0; if (Math.abs(ct - lastTimeVal) > 0.1) { if (Math.abs(ct - lastTimeVal) > 0.5) stallRetries = 0; lastTimeVal = ct; lastProgressAt = Date.now(); isBuffering = false; cancelSpinShow(); } if (el.paused === false && !recoveryInFlight) scheduleStallRecovery(); } });
  el.addEventListener('playing', () => { if (el === activeEl()) { stallRetries = 0; isBuffering = false; lastProgressAt = Date.now(); hideLoading(); scheduleStallRecovery(); } });
  el.addEventListener('waiting', () => { if (el === activeEl()) { isBuffering = true; scheduleSpinShow(); if (!recoveryInFlight) scheduleStallRecovery(); } });
  el.addEventListener('stalled', () => { if (el === activeEl()) { isBuffering = true; scheduleSpinShow(); if (!recoveryInFlight) scheduleStallRecovery(); } });
  el.addEventListener('pause', () => { if (el === activeEl()) clearStallWatch(); });
  el.addEventListener('ended', () => { if (el === activeEl()) clearStallWatch(); });
  el.addEventListener('error', () => {
    if (el !== activeEl()) return;
    clearStallWatch();
    if (typeof tryMoviSoftwareDecode === 'function' && tryMoviSoftwareDecode(true)) {
      return;
    }
    hideLoading();
    showToast('Stream error — tap Retry or use External Player');
  });
  el.addEventListener('loadedmetadata', () => {
    if (el === activeEl() && pendingResume > 5) {
      try { el.currentTime = pendingResume; } catch (_) {}
      pendingResume = 0;
    }
  }, { once: true });
});

// Register playback view once
(function wireViews(){
  let reg = false;
  const key = 'amz-play-view-' + SHORT_CODE;
  let tok = '';
  try {
    tok = localStorage.getItem(key) || ((crypto.randomUUID ? crypto.randomUUID() : 'v-' + Date.now()) + '-visitor');
    localStorage.setItem(key, tok);
  } catch (_) { tok = 'v-' + Date.now() + '-visitor'; }
  const send = () => {
    if (reg) return; reg = true;
    fetch('/api/views/' + encodeURIComponent(SHORT_CODE), {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ visitor_token: tok })
    }).catch(() => {});
  };
  [mp].forEach(el => {
    el?.addEventListener('play', send, { once: true });
    el?.addEventListener('playing', send, { once: true });
  });
})();

// Boot Movi-Player (exclusive player engine)
function loadScript(src) { return new Promise((res, rej) => { const s = document.createElement('script'); s.src = src; s.async = true; s.onload = res; s.onerror = rej; document.head.appendChild(s); }); }
(function defineCustomPlayer() {
  if (customElements.get('custom-player')) return;

  const UNSUPPORTED_AUDIO_RE = /^(ac3|eac3|dts|dca|truehd|mlp|mp2|wma)/i;
  const LANG_MAP = {
    eng: 'English', en: 'English', hin: 'Hindi', hi: 'Hindi', jpn: 'Japanese', ja: 'Japanese',
    kor: 'Korean', ko: 'Korean', spa: 'Spanish', es: 'Spanish', fra: 'French', fre: 'French', fr: 'French',
    deu: 'German', ger: 'German', de: 'German', ita: 'Italian', it: 'Italian', por: 'Portuguese', pt: 'Portuguese',
    rus: 'Russian', ru: 'Russian', ara: 'Arabic', ar: 'Arabic', zho: 'Chinese', chi: 'Chinese', zh: 'Chinese',
    tam: 'Tamil', ta: 'Tamil', tel: 'Telugu', te: 'Telugu', mal: 'Malayalam', ml: 'Malayalam',
    kan: 'Kannada', kn: 'Kannada', ben: 'Bengali', bn: 'Bengali', mar: 'Marathi', mr: 'Marathi',
    guj: 'Gujarati', gu: 'Gujarati', pan: 'Punjabi', pa: 'Punjabi', urd: 'Urdu', ur: 'Urdu', und: 'Unknown'
  };

  function svgSkip(dir, sec) {
    const num = String(sec || 10);
    if (dir === 'rw') {
      return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M12.5 5.5A7.5 7.5 0 1 1 5.3 11"/><path d="M5 4v4.5h4.5"/><text x="12" y="15.2" text-anchor="middle" font-size="6.6" font-weight="800" fill="currentColor" stroke="none" font-family="system-ui,sans-serif">' + num + '</text></svg>';
    }
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M11.5 5.5A7.5 7.5 0 1 0 18.7 11"/><path d="M19 4v4.5h-4.5"/><text x="12" y="15.2" text-anchor="middle" font-size="6.6" font-weight="800" fill="currentColor" stroke="none" font-family="system-ui,sans-serif">' + num + '</text></svg>';
  }

  const ICO = {
    play: '<svg viewBox="0 0 24 24" fill="currentColor" stroke="none"><path d="M8.66 4.99 L18.06 10.54 A1.7 1.7 0 0 1 18.06 13.46 L8.66 19.01 A1.7 1.7 0 0 1 6.10 17.55 L6.10 6.45 A1.7 1.7 0 0 1 8.66 4.99 Z"/></svg>',
    pause: '<svg viewBox="0 0 24 24" fill="currentColor" stroke="none"><rect x="6.4" y="4.75" width="3.8" height="14.5" rx="1.45"/><rect x="13.8" y="4.75" width="3.8" height="14.5" rx="1.45"/></svg>',
    vol: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M4.25 9.2h3.2l4.3-3.55v12.7l-4.3-3.55h-3.2a1.5 1.5 0 0 1-1.5-1.5v-2.6a1.5 1.5 0 0 1 1.5-1.5Z"/><path d="M15.15 9.05a4.2 4.2 0 0 1 0 5.9M18.15 6.15a8.25 8.25 0 0 1 0 11.7"/></svg>',
    volLow: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M4.25 9.2h3.2l4.3-3.55v12.7l-4.3-3.55h-3.2a1.5 1.5 0 0 1-1.5-1.5v-2.6a1.5 1.5 0 0 1 1.5-1.5Z"/><path d="M15.15 9.05a4.2 4.2 0 0 1 0 5.9"/></svg>',
    muted: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M4.25 9.2h3.2l4.3-3.55v12.7l-4.3-3.55h-3.2a1.5 1.5 0 0 1-1.5-1.5v-2.6a1.5 1.5 0 0 1 1.5-1.5Zm11.95-.2 5.1 5.1m0-5.1-5.1 5.1"/></svg>',
    sun: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2.5v2.2M12 19.3v2.2M4.93 4.93l1.55 1.55M17.52 17.52l1.55 1.55M2.5 12h2.2M19.3 12h2.2M4.93 19.07l1.55-1.55M17.52 6.48l1.55-1.55"/></svg>',
    audio: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M9 17.4V6.7l10.5-2.15v10.7"/><ellipse cx="6.15" cy="18" rx="2.85" ry="2.35"/><ellipse cx="16.65" cy="15.8" rx="2.85" ry="2.35"/></svg>',
    sub: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="2.75" y="4.75" width="18.5" height="14.5" rx="3"/><path d="M6.75 13.25h4.5m2.5 0h3.5M6.75 16.25h3m2.5 0h5"/></svg>',
    aspect: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="2.75" y="4.25" width="18.5" height="15.5" rx="3"/><rect x="6" y="8" width="12" height="8" rx="1.2"/></svg>',
    rotate: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="7" width="13" height="10" rx="2"/><path d="M19.5 11.5a5.5 5.5 0 0 0-5.5-5.5h-1"/><path d="M15 3.8L12.5 6l2.5 2.2"/></svg>',
    lock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2.5"/><path d="M8 11V7.5a4 4 0 0 1 8 0V11"/></svg>',
    unlock: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2.5"/><path d="M8 11V7.5a4 4 0 0 1 7.6-1.7"/></svg>',
    settings: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7.25h5m3 0h8M4 16.75h8m3 0h5"/><circle cx="10.5" cy="7.25" r="1.75"/><circle cx="13.5" cy="16.75" r="1.75"/></svg>',
    pip: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><rect x="2.75" y="4.25" width="18.5" height="15.5" rx="2.75"/><rect x="11.5" y="11" width="7.2" height="5.4" rx="1.2" fill="currentColor" stroke="none"/></svg>',
    fs: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/></svg>',
    fsExit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="M9 4v5H4M15 4v5h5M20 15h-5v5M4 15h5v5"/></svg>'
  };

  function fmtT(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    return h > 0
      ? (h + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0'))
      : (m + ':' + String(s).padStart(2, '0'));
  }

  /* TRACK_LANG_V159 */
  const EXTRA_LANG_MAP = {
    hin:'Hindi', hi:'Hindi', tam:'Tamil', ta:'Tamil', tel:'Telugu', te:'Telugu',
    eng:'English', en:'English', jpn:'Japanese', ja:'Japanese', kor:'Korean', ko:'Korean',
    mal:'Malayalam', ml:'Malayalam', kan:'Kannada', kn:'Kannada', mar:'Marathi', mr:'Marathi',
    ben:'Bengali', bn:'Bengali', guj:'Gujarati', gu:'Gujarati', pan:'Punjabi', pun:'Punjabi', pa:'Punjabi',
    ori:'Odia', ory:'Odia', or:'Odia', urd:'Urdu', ur:'Urdu', asm:'Assamese', as:'Assamese', bho:'Bhojpuri',
    spa:'Spanish', es:'Spanish', fre:'French', fra:'French', fr:'French', ger:'German', deu:'German', de:'German',
    chi:'Chinese', zho:'Chinese', zh:'Chinese', ara:'Arabic', ar:'Arabic', rus:'Russian', ru:'Russian',
    ita:'Italian', it:'Italian', por:'Portuguese', pt:'Portuguese', ind:'Indonesian', id:'Indonesian',
    tha:'Thai', th:'Thai', vie:'Vietnamese', vi:'Vietnamese'
  };
  function niceLang(code) {
    const k = String(code || '').toLowerCase().trim();
    const b = k.split(/[-_]/)[0];
    return EXTRA_LANG_MAP[k] || EXTRA_LANG_MAP[b] || LANG_MAP[k] || LANG_MAP[b] || (b && b !== 'und' ? b.toUpperCase() : '');
  }
  function formatMoviTrackLabel(rawLabel, lang, fallback) {
    const friendly = niceLang(lang);
    const lCode = String(lang || '').toLowerCase().trim();
    const bCode = lCode.split(/[-_]/)[0];
    const lbl = String(rawLabel || '').trim();
    const isGeneric = !lbl || /^(track|audio(\s*track)?|sub(title)?(\s*track)?|stream)\s*\d*$/i.test(lbl) || /^(und|unknown|default)$/i.test(lbl) || lbl.toLowerCase() === lCode || lbl.toLowerCase() === bCode;
    if (isGeneric) return friendly || fallback;
    if (friendly && !lbl.toLowerCase().includes(friendly.toLowerCase())) return friendly + ' · ' + lbl;
    return lbl;
  }

  function srtToVtt(srt) {
    const clean = String(srt || '').replace(/^\uFEFF/, '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
    const converted = clean.replace(/(\d{2}:\d{2}:\d{2}),(\d{3})/g, '$1.$2');
    return 'WEBVTT\n\n' + converted;
  }


  const CP_LANG_LIST = [
    ['auto', 'Auto'], ['english', 'English'], ['hindi', 'Hindi'],
    ['telugu', 'Telugu'], ['tamil', 'Tamil'], ['malayalam', 'Malayalam'],
    ['kannada', 'Kannada'], ['bengali', 'Bengali'], ['marathi', 'Marathi'],
    ['gujarati', 'Gujarati'], ['punjabi', 'Punjabi'], ['odia', 'Odia'],
    ['urdu', 'Urdu'], ['assamese', 'Assamese'], ['bhojpuri', 'Bhojpuri'],
    ['japanese', 'Japanese'], ['korean', 'Korean']
  ];
  const CP_LANG_ALIASES = {
    english: ['en', 'eng', 'english'],
    hindi: ['hi', 'hin', 'hindi'],
    telugu: ['te', 'tel', 'telugu'],
    tamil: ['ta', 'tam', 'tamil'],
    malayalam: ['ml', 'mal', 'malayalam'],
    kannada: ['kn', 'kan', 'kannada'],
    bengali: ['bn', 'ben', 'bangla', 'bengali'],
    marathi: ['mr', 'mar', 'marathi'],
    gujarati: ['gu', 'guj', 'gujarati'],
    punjabi: ['pa', 'pan', 'punjabi'],
    odia: ['or', 'ori', 'odia', 'oriya'],
    urdu: ['ur', 'urd', 'urdu'],
    assamese: ['as', 'asm', 'assamese'],
    bhojpuri: ['bho', 'bhojpuri'],
    japanese: ['ja', 'jpn', 'japanese'],
    korean: ['ko', 'kor', 'korean']
  };
  function matchAudioTrackByLang(tracks, langKey) {
    if (!Array.isArray(tracks) || !tracks.length || !langKey || langKey === 'auto') return null;
    const aliases = CP_LANG_ALIASES[langKey] || [String(langKey).toLowerCase()];
    const fullNames = aliases.filter(a => a.length >= 4);
    for (const tr of tracks) {
      const rawCode = String(tr.language || tr.lang || '').trim().toLowerCase();
      const baseCode = rawCode.split(/[-_]/)[0];
      if (rawCode && aliases.some(a => rawCode === a || baseCode === a)) return tr;
      const text = (String(tr.label || '') + ' ' + String(tr.title || '')).toLowerCase();
      if (fullNames.some(w => new RegExp('(^|[^a-z])' + w + '([^a-z]|$)').test(text))) return tr;
    }
    return null;
  }
  function loadPrefs() {
    try {
      const p = JSON.parse(localStorage.getItem('cp_prefs_v1') || '{}');
      const dq = ['auto', '480p', '720p', '1080p'].includes(p.defaultQuality) ? p.defaultQuality : 'auto';
      const dl = CP_LANG_LIST.some(x => x[0] === p.defaultLang) ? p.defaultLang : 'auto';
      return {
        skipSec: [5, 10, 15, 30].includes(Number(p.skipSec)) ? Number(p.skipSec) : 10,
        subSize: ['small', 'normal', 'large', 'xl'].includes(p.subSize) ? p.subSize : 'normal',
        subColor: ['white', 'yellow', 'cyan'].includes(p.subColor) ? p.subColor : 'white',
        subBg: ['dark', 'dim', 'none'].includes(p.subBg) ? p.subBg : 'dark',
        bgPlay: p.bgPlay !== false,
        autoResume: p.autoResume !== false,
        gestures: p.gestures !== false,
        doubleTap: p.doubleTap !== false,
        holdSpeed: p.holdSpeed !== false,
        autoRotate: p.autoRotate !== false,
        playerSize: ['compact', 'standard', 'large', 'full'].includes(p.playerSize) ? p.playerSize : '',
        defaultQuality: dq,
        defaultLang: dl
      };
    } catch (_) {
      return {
        skipSec: 10, subSize: 'normal', subColor: 'white', subBg: 'dark',
        bgPlay: true, autoResume: true, gestures: true, doubleTap: true, holdSpeed: true, autoRotate: true, playerSize: '',
        defaultQuality: 'auto', defaultLang: 'auto'
      };
    }
  }

  function savePrefs(p) {
    try { localStorage.setItem('cp_prefs_v1', JSON.stringify(p)); } catch (_) {}
  }

  function saveHistoryItem(code, title, t, d) {
    if (!code || t < 5) return;
    try {
      const list = JSON.parse(localStorage.getItem('cp_history_v1') || '[]');
      const filtered = Array.isArray(list) ? list.filter((x) => x && x.code !== code) : [];
      filtered.unshift({ code: code, title: title || code, t: Math.floor(t), d: Math.floor(d || 0), at: Date.now() });
      localStorage.setItem('cp_history_v1', JSON.stringify(filtered.slice(0, 20)));
    } catch (_) {}
  }

  class CustomPlayerElement extends HTMLElement {
    static get observedAttributes() {
      return ['src', 'controls', 'autoplay', 'muted', 'loop', 'poster', 'playsinline', 'preload', 'themecolor'];
    }

    constructor() {
      super();
      this._src = '';
      this._directSrc = '';
      this._shortCode = '';
      this._baseOrigin = '';
      this._remuxMode = false;
      this._remuxOffset = 0;
      this._knownDuration = 0;
      this._activeAudioIdx = 0;
      this._activeSubIdx = null;
      this._audioTracks = [];
      this._subTracks = [];
      this._extSubUrls = [];
      this._subDelay = 0;
      this._probedFor = '';
      this._autoRemuxAttempted = false;
      this._hideTimer = null;
      this._hudTimer = null;
      this._meterTimer = null;
      this._rippleTimer = null;
      this._pendingSeekTime = null;
      this._seekDebounce = null;
      this._locked = false;
      this._brightness = 1;
      this._boostVol = 1;
      this._audioCtx = null;
      this._gainNode = null;
      this._aspectIdx = 0;
      this._prefs = loadPrefs();
      this._resumeApplied = false;
      this._lastSaveAt = 0;
      this._rafPending = false;
      this._lastUi = { cur: -1, dur: -1, buf: -1, paused: null, muted: null, vol: -1 };
      this._ac = null;

      const sr = this.attachShadow({ mode: 'open' });
      sr.innerHTML =
        '<style>' +
        ':host{display:block;position:relative;width:100%;height:100%;background:#000;overflow:hidden;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;--cp-accent:#ff7a00;--cp-sub-size:1.05em;--cp-sub-color:#fff;--cp-sub-bg:rgba(8,10,16,.84);user-select:none;-webkit-user-select:none;-webkit-tap-highlight-color:transparent;touch-action:manipulation}' +
        ':host(.cp-fs){touch-action:none}' +
        '.cp-video-wrap{position:relative;width:100%;height:100%;display:flex;align-items:center;justify-content:center;overflow:hidden;background:#000}' +
        '.cp-video-wrap movi-player{width:100%;height:100%;display:block;background:#000}' +
        '.cp-video-wrap movi-player::part(controls){display:none!important;opacity:0!important;pointer-events:none!important}' +
        'video{width:100%;height:100%;display:block;background:#000;object-fit:contain;transition:filter .08s linear,transform .22s cubic-bezier(.22,1,.36,1)}' +
        'video::cue{background:var(--cp-sub-bg);color:var(--cp-sub-color);font-size:var(--cp-sub-size);line-height:1.4;text-shadow:0 1px 4px rgba(0,0,0,.95);padding:2px 6px;border-radius:4px}' +
        '.cp-spin{position:absolute;inset:0;display:none;align-items:center;justify-content:center;pointer-events:none;z-index:4}' +
        ':host([controls]) .cp-spin.on{display:flex}' +
        '.cp-spin-ring{width:46px;height:46px;border-radius:50%;border:3px solid rgba(255,255,255,.16);border-top-color:var(--cp-accent);animation:cpSpin .68s linear infinite}' +
        '@keyframes cpSpin{to{transform:rotate(360deg)}}' +
        '.cp-center-play{position:absolute;left:50%;top:50%;transform:translate(-50%,-50%) scale(1);z-index:5;width:64px;height:64px;border-radius:50%;border:1px solid rgba(255,255,255,.24);background:rgba(12,16,26,.72);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);color:#fff;display:none;align-items:center;justify-content:center;cursor:pointer;box-shadow:0 14px 36px rgba(0,0,0,.6);transition:transform .16s cubic-bezier(.22,1,.36,1),background .16s ease}' +
        ':host([controls].cp-paused:not(.cp-locked)) .cp-center-play{display:flex}' +
        '.cp-center-play:hover{transform:translate(-50%,-50%) scale(1.08);background:var(--cp-accent)}' +
        '.cp-center-play:active{transform:translate(-50%,-50%) scale(.95)}' +
        '.cp-center-play svg{width:28px;height:28px;margin-left:2px}' +
        '.cp-hud{position:absolute;top:22%;left:50%;transform:translate(-50%,-50%) scale(.96);z-index:9;padding:9px 18px;border-radius:999px;background:rgba(10,14,22,.88);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border:1px solid rgba(255,255,255,.16);color:#fff;font-size:13px;font-weight:700;letter-spacing:.2px;pointer-events:none;opacity:0;transition:opacity .15s ease,transform .15s ease;white-space:nowrap;box-shadow:0 10px 28px rgba(0,0,0,.55)}' +
        '.cp-hud.show{opacity:1;transform:translate(-50%,-50%) scale(1)}' +
        '.cp-meter{position:absolute;top:50%;transform:translateY(-50%);z-index:9;display:flex;flex-direction:column;align-items:center;gap:8px;padding:10px 9px;border-radius:16px;background:rgba(10,14,22,.84);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border:1px solid rgba(255,255,255,.15);color:#fff;pointer-events:none;opacity:0;transition:opacity .15s ease;box-shadow:0 12px 28px rgba(0,0,0,.55)}' +
        '.cp-meter.left{left:18px}.cp-meter.right{right:18px}.cp-meter.show{opacity:1}' +
        '.cp-meter svg{width:17px;height:17px;color:var(--cp-accent)}' +
        '.cp-meter-track{width:5px;height:96px;border-radius:999px;background:rgba(255,255,255,.2);position:relative;overflow:hidden}' +
        '.cp-meter-fill{position:absolute;left:0;right:0;bottom:0;border-radius:999px;background:var(--cp-accent);height:50%;transition:height .04s linear}' +
        '.cp-meter-val{font-size:10.5px;font-weight:800;font-variant-numeric:tabular-nums;min-width:28px;text-align:center}' +
        '.cp-ripple{position:absolute;top:14%;bottom:18%;width:36%;z-index:7;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;color:#fff;font-size:14px;font-weight:800;pointer-events:none;opacity:0;transition:opacity .16s ease;background:radial-gradient(circle at center,rgba(255,255,255,.16) 0%,transparent 72%);border-radius:50%}' +
        '.cp-ripple.left{left:3%}.cp-ripple.right{right:3%}.cp-ripple.show{opacity:1}' +
        '.cp-unlock{position:absolute;left:max(14px,env(safe-area-inset-left));bottom:max(14px,env(safe-area-inset-bottom));z-index:14;height:38px;padding:0 15px;border-radius:999px;border:1px solid rgba(255,122,0,.6);background:rgba(10,14,22,.92);backdrop-filter:blur(12px);color:#ffb26b;font-size:12.5px;font-weight:700;display:none;align-items:center;gap:7px;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.65)}' +
        ':host(.cp-locked) .cp-unlock{display:inline-flex;opacity:.48;transition:opacity .18s ease}' +
        ':host(.cp-locked) .cp-unlock.show,:host(.cp-locked) .cp-unlock:hover{opacity:1}' +
        '.cp-unlock svg{width:15px;height:15px}' +
        '.cp-bar{display:none;position:absolute;left:0;right:0;bottom:0;z-index:8;padding:42px max(14px,env(safe-area-inset-right)) max(11px,env(safe-area-inset-bottom)) max(14px,env(safe-area-inset-left));background:linear-gradient(0deg,rgba(4,6,12,.95) 0%,rgba(4,6,12,.72) 58%,transparent 100%);color:#fff;flex-direction:column;gap:8px;transition:opacity .22s cubic-bezier(.22,1,.36,1),transform .22s cubic-bezier(.22,1,.36,1)}' +
        ':host([controls]) .cp-bar{display:flex}' +
        ':host([controls].cp-idle) .cp-bar,:host(.cp-locked) .cp-bar{opacity:0;transform:translateY(10px);pointer-events:none}' +
        '.cp-prog{position:relative;height:22px;display:flex;align-items:center;cursor:pointer;touch-action:none}' +
        '.cp-track{position:relative;width:100%;height:4px;border-radius:999px;background:rgba(255,255,255,.22);transition:height .14s ease}' +
        '.cp-prog:hover .cp-track,.cp-prog.scrubbing .cp-track{height:6px}' +
        '.cp-buf{position:absolute;left:0;top:0;bottom:0;border-radius:999px;background:rgba(255,255,255,.36);width:0%}' +
        '.cp-fill{position:absolute;left:0;top:0;bottom:0;border-radius:999px;background:var(--cp-accent);width:0%}' +
        '.cp-thumb{position:absolute;top:50%;width:14px;height:14px;border-radius:50%;background:#fff;border:2.5px solid var(--cp-accent);transform:translate(-50%,-50%) scale(.9);box-shadow:0 2px 8px rgba(0,0,0,.65);transition:transform .14s ease;left:0%}' +
        '.cp-prog:hover .cp-thumb,.cp-prog.scrubbing .cp-thumb{transform:translate(-50%,-50%) scale(1.22)}' +
        '.cp-tip{position:absolute;bottom:24px;transform:translateX(-50%);padding:4px 9px;border-radius:7px;background:rgba(12,16,26,.96);border:1px solid rgba(255,255,255,.18);color:#fff;font-size:11px;font-weight:700;font-variant-numeric:tabular-nums;pointer-events:none;opacity:0;transition:opacity .12s ease;white-space:nowrap;box-shadow:0 6px 16px rgba(0,0,0,.5)}' +
        '.cp-prog:hover .cp-tip.show,.cp-prog.scrubbing .cp-tip.show{opacity:1}' +
        '.cp-row{display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:nowrap}' +
        '.cp-grp{display:flex;align-items:center;gap:3px;position:relative;min-width:0}' +
        '.cp-btn{height:34px;min-width:34px;padding:0 8px;border-radius:10px;border:1px solid transparent;background:transparent;color:#f8fafc;font-size:12px;font-weight:700;cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:5px;transition:background .15s ease,border-color .15s ease,transform .1s ease;white-space:nowrap}' +
        '.cp-btn:hover{background:rgba(255,255,255,.14);border-color:rgba(255,255,255,.16)}' +
        '.cp-btn:active{transform:scale(.91)}' +
        '.cp-btn svg{width:18px;height:18px;display:block;flex:0 0 auto}' +
        '.cp-vol-wrap{display:inline-flex;align-items:center;gap:2px}' +
        '.cp-vol-slider{width:0;opacity:0;transition:width .18s ease,opacity .18s ease;accent-color:var(--cp-accent);cursor:pointer;height:4px;margin:0}' +
        '.cp-vol-wrap:hover .cp-vol-slider,.cp-vol-wrap:focus-within .cp-vol-slider{width:64px;opacity:1;margin:0 4px}' +
        '.cp-time{font-size:11.5px;font-weight:700;color:#e2e8f0;font-variant-numeric:tabular-nums;margin-left:4px;white-space:nowrap}' +
        '.cp-pop{position:absolute;bottom:44px;right:0;min-width:225px;max-width:min(290px,88vw);max-height:min(265px,56vh);overflow:auto;background:rgba(12,16,26,.96);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);border:1px solid rgba(255,255,255,.16);border-radius:14px;padding:8px;display:none;flex-direction:column;gap:3px;z-index:20;box-shadow:0 18px 42px rgba(0,0,0,.78);overscroll-behavior:contain}' +
        '.cp-pop.open{display:flex;animation:cpPopIn .16s cubic-bezier(.22,1,.36,1)}' +
        '@keyframes cpPopIn{from{opacity:0;transform:translateY(6px) scale(.97)}to{opacity:1;transform:translateY(0) scale(1)}}' +
        '.cp-pop-title{font-size:10.5px;font-weight:800;letter-spacing:.75px;text-transform:uppercase;color:#94a3b8;padding:4px 8px 6px;display:flex;align-items:center;justify-content:space-between}' +
        '.cp-pop button{background:transparent;border:0;color:#e2e8f0;text-align:left;padding:8px 10px;border-radius:9px;font-size:12px;font-weight:600;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:8px}' +
        '.cp-pop button:hover{background:rgba(255,255,255,.1)}' +
        '.cp-pop button.act{background:rgba(255,122,0,.22);color:#ffb26b;font-weight:700}' +
        '.cp-pop-row{display:flex;align-items:center;justify-content:space-between;gap:6px;padding:5px 8px;border-top:1px solid rgba(255,255,255,.08);margin-top:3px}' +
        '.cp-mini-btn{background:rgba(255,255,255,.1)!important;padding:5px 9px!important;border-radius:7px!important;font-size:11px!important;font-weight:700!important}' +
        '.cp-mini-btn.act{background:rgba(255,144,0,.28)!important;color:#ffb26b!important;border:1px solid rgba(255,144,0,.5)!important}' +
        '.cp-lang-sel{background:#0f172a;color:#f8fafc;border:1px solid rgba(255,255,255,.18);border-radius:7px;padding:4px 6px;font-size:11.5px;font-weight:600;max-width:136px;outline:none}' +
        '@media(max-width:768px){.cp-btn{height:32px;min-width:30px;padding:0 6px;font-size:11px}.cp-btn .cp-lbl{display:none}.cp-vol-slider{display:none!important}}' +
        '@media(max-width:540px){.cp-bar{padding:24px 10px max(8px,env(safe-area-inset-bottom)) 10px;gap:4px}.cp-row{flex-wrap:wrap;gap:4px}.cp-grp{width:100%;justify-content:space-between}.cp-btn{height:32px;min-width:32px;padding:0 5px}.cp-btn svg{width:17px;height:17px}.cp-time{font-size:11px;margin-left:auto}.cp-pop{position:fixed;left:10px;right:10px;bottom:86px;max-width:none;min-width:0}}' +
        '@media(max-height:460px){.cp-bar{padding:20px max(14px,env(safe-area-inset-right)) max(8px,env(safe-area-inset-bottom)) max(14px,env(safe-area-inset-left));gap:4px}.cp-pop{max-height:62vh}}' +
        '</style>' +
        '<div class="cp-video-wrap"><movi-player part="video" playsinline webkit-playsinline x5-playsinline preload="auto" fetchpriority="high" sw="auto" noerrorscreen nohotkeys theme="dark" themecolor="#ff7a00"></movi-player></div>' +
        '<div class="cp-spin" part="spinner"><div class="cp-spin-ring"></div></div>' +
        '<button type="button" class="cp-center-play" aria-label="Play">' + ICO.play + '</button>' +
        '<div class="cp-hud"></div>' +
        '<div class="cp-meter left"><div class="cp-meter-ico">' + ICO.sun + '</div><div class="cp-meter-track"><div class="cp-meter-fill"></div></div><div class="cp-meter-val">100%</div></div>' +
        '<div class="cp-meter right"><div class="cp-meter-ico">' + ICO.vol + '</div><div class="cp-meter-track"><div class="cp-meter-fill"></div></div><div class="cp-meter-val">100%</div></div>' +
        '<div class="cp-ripple left"><span>«</span><span class="cp-rip-txt">10s</span></div>' +
        '<div class="cp-ripple right"><span>»</span><span class="cp-rip-txt">10s</span></div>' +
        '<button type="button" class="cp-unlock">' + ICO.unlock + '<span>Unlock</span></button>' +
        '<input type="file" class="cp-sub-file" accept=".vtt,.srt,text/vtt,application/x-subrip" hidden>' +
        '<div class="cp-bar" part="controls">' +
          '<div class="cp-prog" part="progress-container">' +
            '<div class="cp-track"><div class="cp-buf"></div><div class="cp-fill"></div><div class="cp-thumb"></div></div>' +
            '<div class="cp-tip">0:00</div>' +
          '</div>' +
          '<div class="cp-row">' +
            '<div class="cp-grp">' +
              '<button type="button" class="cp-btn cp-play" title="Play / Pause (Space)" aria-label="Play or Pause">' + ICO.play + '</button>' +
              '<button type="button" class="cp-btn cp-rw" title="Rewind (J)" aria-label="Rewind">' + svgSkip('rw', 10) + '</button>' +
              '<button type="button" class="cp-btn cp-fw" title="Forward (L)" aria-label="Forward">' + svgSkip('fw', 10) + '</button>' +
              '<div class="cp-vol-wrap">' +
                '<button type="button" class="cp-btn cp-vol" title="Mute / Unmute (M)" aria-label="Mute or Unmute">' + ICO.vol + '</button>' +
                '<input type="range" class="cp-vol-slider" min="0" max="3" step="0.05" value="1" aria-label="Volume">' +
              '</div>' +
              '<span class="cp-time">0:00 / 0:00</span>' +
            '</div>' +
            '<div class="cp-grp">' +
              '<button type="button" class="cp-btn cp-aud" title="Audio Tracks" aria-label="Audio Tracks">' + ICO.audio + '<span class="cp-lbl">Audio</span></button>' +
              '<button type="button" class="cp-btn cp-sub" title="Subtitles (C)" aria-label="Subtitles">' + ICO.sub + '<span class="cp-lbl">Sub</span></button>' +
              '<button type="button" class="cp-btn cp-spd" title="Playback Speed" aria-label="Playback Speed">1x</button>' +
              '<button type="button" class="cp-btn cp-asp" title="Aspect Ratio" aria-label="Aspect Ratio">' + ICO.aspect + '</button>' +
              '<button type="button" class="cp-btn cp-rot" title="Rotate Screen (R)" aria-label="Rotate Screen">' + ICO.rotate + '</button>' +
              '<button type="button" class="cp-btn cp-pip" title="Picture-in-Picture" aria-label="Picture in Picture">' + ICO.pip + '</button>' +
              '<button type="button" class="cp-btn cp-lock" title="Lock Controls" aria-label="Lock Controls">' + ICO.lock + '</button>' +
              '<button type="button" class="cp-btn cp-set" title="Player Settings" aria-label="Player Settings">' + ICO.settings + '</button>' +
              '<button type="button" class="cp-btn cp-fs" title="Fullscreen (F)" aria-label="Fullscreen">' + ICO.fs + '</button>' +
              '<div class="cp-pop cp-aud-pop"></div>' +
              '<div class="cp-pop cp-sub-pop"></div>' +
              '<div class="cp-pop cp-spd-pop"></div>' +
              '<div class="cp-pop cp-set-pop"></div>' +
            '</div>' +
          '</div>' +
        '</div>';

      /* STRICT_MOVI_V151 */
      this._video = sr.querySelector('movi-player');
      this._isMovi = true;
      this._spin = sr.querySelector('.cp-spin');
      this._centerPlay = sr.querySelector('.cp-center-play');
      this._hud = sr.querySelector('.cp-hud');
      this._mLeft = sr.querySelector('.cp-meter.left');
      this._mRight = sr.querySelector('.cp-meter.right');
      this._ripL = sr.querySelector('.cp-ripple.left');
      this._ripR = sr.querySelector('.cp-ripple.right');
      this._unlockBtn = sr.querySelector('.cp-unlock');
      this._subFile = sr.querySelector('.cp-sub-file');
      this._bar = sr.querySelector('.cp-bar');
      this._prog = sr.querySelector('.cp-prog');
      this._bufEl = sr.querySelector('.cp-buf');
      this._fillEl = sr.querySelector('.cp-fill');
      this._thumbEl = sr.querySelector('.cp-thumb');
      this._tipEl = sr.querySelector('.cp-tip');
      this._playBtn = sr.querySelector('.cp-play');
      this._rwBtn = sr.querySelector('.cp-rw');
      this._fwBtn = sr.querySelector('.cp-fw');
      this._volBtn = sr.querySelector('.cp-vol');
      this._volSlider = sr.querySelector('.cp-vol-slider');
      this._timeEl = sr.querySelector('.cp-time');
      this._audBtn = sr.querySelector('.cp-aud');
      this._subBtn = sr.querySelector('.cp-sub');
      this._spdBtn = sr.querySelector('.cp-spd');
      this._aspBtn = sr.querySelector('.cp-asp');
      this._rotBtn = sr.querySelector('.cp-rot');
      this._pipBtn = sr.querySelector('.cp-pip');
      this._lockBtn = sr.querySelector('.cp-lock');
      this._setBtn = sr.querySelector('.cp-set');
      this._fsBtn = sr.querySelector('.cp-fs');
      this._audPop = sr.querySelector('.cp-aud-pop');
      this._subPop = sr.querySelector('.cp-sub-pop');
      this._spdPop = sr.querySelector('.cp-spd-pop');
      this._setPop = sr.querySelector('.cp-set-pop');

      this._applyPrefs();
      this._wireInternalVideo();
      this._wireInternalControls();
      this._wireGesturesAndKeys();
    }

    connectedCallback() {
      this._ac = new AbortController();
      const sig = { signal: this._ac.signal };
      const col = this.getAttribute('themecolor');
      if (col) this.style.setProperty('--cp-accent', col);
      if (this.hasAttribute('muted')) this._video.muted = true;
      if (this.hasAttribute('loop')) this._video.loop = true;
      if (this.hasAttribute('autoplay')) this._video.autoplay = true;
      if (this.hasAttribute('poster')) this._video.poster = this.getAttribute('poster') || '';
      const attrSrc = this.getAttribute('src');
      if (attrSrc && !this._src) this.src = attrSrc;
      this.classList.add('cp-paused');

      document.addEventListener('visibilitychange', () => {
        if (document.hidden && !this._prefs.bgPlay && !this.paused) this.pause();
      }, sig);
      document.addEventListener('click', () => this._closePops(null), sig);
      document.addEventListener('fullscreenchange', () => this._syncFsState(), sig);
      document.addEventListener('webkitfullscreenchange', () => this._syncFsState(), sig);
    }

    disconnectedCallback() {
      if (this._ac) { this._ac.abort(); this._ac = null; }
      clearTimeout(this._hideTimer);
      clearTimeout(this._hudTimer);
      clearTimeout(this._meterTimer);
      clearTimeout(this._rippleTimer);
      clearTimeout(this._seekDebounce);
      this._extSubUrls.forEach((u) => { try { URL.revokeObjectURL(u); } catch (_) {} });
      this._extSubUrls = [];
    }

    attributeChangedCallback(name, _old, val) {
      if (name === 'themecolor' && val) this.style.setProperty('--cp-accent', val);
      else if (name === 'muted') this._video.muted = val !== null;
      else if (name === 'loop') this._video.loop = val !== null;
      else if (name === 'autoplay') this._video.autoplay = val !== null;
      else if (name === 'poster') this._video.poster = val || '';
      else if (name === 'src' && val && val !== this._src) this.src = val;
    }

    _emitState() {
      this.dispatchEvent(new CustomEvent('cp-state', {
        detail: {
          idle: this.classList.contains('cp-idle'),
          locked: this._locked,
          paused: this.paused
        }
      }));
    }

    _showHud(msg) {
      this._hud.textContent = msg;
      this._hud.classList.add('show');
      clearTimeout(this._hudTimer);
      this._hudTimer = setTimeout(() => this._hud.classList.remove('show'), 1200);
    }

    _showMeter(side, pct, label) {
      const el = side === 'left' ? this._mLeft : this._mRight;
      const other = side === 'left' ? this._mRight : this._mLeft;
      other.classList.remove('show');
      el.querySelector('.cp-meter-fill').style.height = Math.max(0, Math.min(100, pct)) + '%';
      el.querySelector('.cp-meter-val').textContent = label;
      if (side === 'right') {
        el.querySelector('.cp-meter-ico').innerHTML = pct <= 0 ? ICO.muted : (pct < 45 ? ICO.volLow : ICO.vol);
      }
      el.classList.add('show');
      clearTimeout(this._meterTimer);
      this._meterTimer = setTimeout(() => el.classList.remove('show'), 950);
    }

    _showRipple(side, txt) {
      const el = side === 'left' ? this._ripL : this._ripR;
      el.querySelector('.cp-rip-txt').textContent = txt;
      el.classList.add('show');
      clearTimeout(this._rippleTimer);
      this._rippleTimer = setTimeout(() => el.classList.remove('show'), 520);
    }

    _applyPrefs() {
      const sMap = { small: '0.86em', normal: '1.05em', large: '1.28em', xl: '1.52em' };
      const cMap = { white: '#ffffff', yellow: '#fde047', cyan: '#67e8f9' };
      const bMap = { dark: 'rgba(8,10,16,.86)', dim: 'rgba(8,10,16,.48)', none: 'transparent' };
      this.style.setProperty('--cp-sub-size', sMap[this._prefs.subSize] || '1.05em');
      this.style.setProperty('--cp-sub-color', cMap[this._prefs.subColor] || '#ffffff');
      this.style.setProperty('--cp-sub-bg', bMap[this._prefs.subBg] || 'rgba(8,10,16,.86)');
      if (this._rwBtn) this._rwBtn.innerHTML = svgSkip('rw', this._prefs.skipSec);
      if (this._fwBtn) this._fwBtn.innerHTML = svgSkip('fw', this._prefs.skipSec);
      const stg = this.closest('#playerWrapper');
      if (stg) {
        if (this._prefs.playerSize) stg.setAttribute('data-cp-size', this._prefs.playerSize);
        else stg.removeAttribute('data-cp-size');
      }
    }

    _closePops(except) {
      [this._audPop, this._subPop, this._spdPop, this._setPop].forEach((p) => {
        if (p && p !== except) p.classList.remove('open');
      });
    }

    _syncFsState() {
      const host = this.closest('#playerWrapper') || this;
      const isFs = !!(document.fullscreenElement || document.webkitFullscreenElement || host.classList.contains('is-pseudo-fs'));
      this.classList.toggle('cp-fs', isFs);
      this._fsBtn.innerHTML = isFs ? ICO.fsExit : ICO.fs;
      if (!isFs) {
        host.classList.remove('is-landscape-rot');
        try { screen.orientation?.unlock?.(); } catch (_) {}
      }
    }

    _wireMediaSession() {
      if (!('mediaSession' in navigator)) return;
      try {
        const titleEl = document.querySelector('.p4u-title');
        const titleTxt = (titleEl && titleEl.textContent) ? titleEl.textContent.trim() : document.title;
        const poster = this.getAttribute('poster') || this._video.poster || '';
        if (typeof MediaMetadata !== 'undefined') {
          navigator.mediaSession.metadata = new MediaMetadata({
            title: titleTxt,
            artwork: poster ? [{ src: poster, sizes: '512x512', type: 'image/jpeg' }] : []
          });
        }
        navigator.mediaSession.setActionHandler('play', () => this.play().catch(() => {}));
        navigator.mediaSession.setActionHandler('pause', () => this.pause());
        navigator.mediaSession.setActionHandler('seekbackward', () => this.fastSeek(Math.max(0, this.currentTime - this._prefs.skipSec)));
        navigator.mediaSession.setActionHandler('seekforward', () => this.fastSeek(this.currentTime + this._prefs.skipSec));
      } catch (_) {}
    }

    _wireInternalVideo() {
      const v = this._video;
      const forward = [
        'play', 'playing', 'pause', 'ended', 'timeupdate', 'progress',
        'loadedmetadata', 'loadeddata', 'canplay', 'canplaythrough',
        'waiting', 'stalled', 'seeking', 'seeked', 'volumechange',
        'ratechange', 'durationchange', 'durationChange', 'emptied',
        'trackschange', 'audiotrackchange', 'subtitletrackchange',
        'loadStart', 'loadEnd', 'bufferUpdate'
      ];
      forward.forEach((evt) => {
        v.addEventListener(evt, () => {
          if (evt === 'waiting' || evt === 'stalled' || evt === 'seeking' || evt === 'loadStart') this._spin.classList.add('on');
          if (evt === 'playing' || evt === 'canplay' || evt === 'loadeddata' || evt === 'loadEnd') this._pendingSeekTime = null;
          if (evt === 'playing' || evt === 'canplay' || evt === 'seeked' || evt === 'pause' || evt === 'ended' || evt === 'loadEnd') {
            this._spin.classList.remove('on');
          }
          if ((evt === 'loadStart' || evt === 'loadedmetadata') && v.player && typeof v.player.setMaxBufferSize === 'function') {
            try { v.player.setMaxBufferSize(96); } catch (_) {}
          }
          if (evt === 'play' || evt === 'playing') {
            this.classList.remove('cp-paused');
            if (this._audioCtx && this._audioCtx.state === 'suspended') this._audioCtx.resume().catch(() => {});
            this._bumpIdle();
          }
          if (evt === 'pause' || evt === 'ended') {
            this.classList.add('cp-paused');
            this.classList.remove('cp-idle');
            this._emitState();
          }
          if ((evt === 'loadedmetadata' || evt === 'canplay') && this._desiredRate && Math.abs(v.playbackRate - this._desiredRate) > 0.02) { try { v.playbackRate = this._desiredRate; } catch (_) {} }
          if ((evt === 'loadedmetadata' || evt === 'durationchange' || evt === 'durationChange') && Number.isFinite(v.duration) && v.duration > (this._knownDuration || 0)) {
            this._knownDuration = v.duration;
          }
          if (evt === 'trackschange' || evt === 'loadEnd') { this._syncNativeTracks(); }
          if (evt === 'loadedmetadata') {
            this._syncNativeTracks();
            this._wireMediaSession();
            if (!this._resumeApplied && this._prefs.autoResume && this._shortCode) {
              this._resumeApplied = true;
              try {
                const saved = Number(localStorage.getItem('cp_res_' + this._shortCode) || 0);
                const dur = this.duration;
                if (saved > 8 && (!dur || saved < dur - 15)) {
                  this.fastSeek(saved);
                  this._showHud('Resumed from ' + fmtT(saved));
                }
              } catch (_) {}
            }
          }
          if (evt === 'timeupdate' && this._shortCode && this._prefs.autoResume) {
            const now = Date.now();
            if (now - this._lastSaveAt > 4000 && this.currentTime > 5) {
              this._lastSaveAt = now;
              try {
                localStorage.setItem('cp_res_' + this._shortCode, String(Math.floor(this.currentTime)));
                const titleEl = document.querySelector('.p4u-title');
                saveHistoryItem(this._shortCode, titleEl ? titleEl.textContent.trim() : '', this.currentTime, this.duration);
              } catch (_) {}
            }
          }
          if (evt === 'timeupdate' || evt === 'progress' || evt === 'bufferUpdate' || evt === 'loadedmetadata' || evt === 'durationchange' || evt === 'durationChange' || evt === 'play' || evt === 'pause' || evt === 'volumechange') {
            this._scheduleBarSync();
          }
          this.dispatchEvent(new Event(evt));
        });
      });

      try {
        if (v.player && typeof v.player.on === 'function') {
          v.player.on('tracksChange', () => this._syncNativeTracks());
          v.player.on('audioTrackChange', () => this._syncNativeTracks());
          v.player.on('subtitleTrackChange', () => this._syncNativeTracks());
        }
      } catch (_) {}
      /* STRICT_MOVI_V152 */
      v.addEventListener('error', () => {
        this._spin.classList.remove('on');
        this.dispatchEvent(new Event('error'));
      });
    }

    _scheduleBarSync() {
      if (this._rafPending) return;
      this._rafPending = true;
      requestAnimationFrame(() => {
        this._rafPending = false;
        this._syncBarUI();
      });
    }

    _bumpIdle() {
      const wasIdle = this.classList.contains('cp-idle');
      this.classList.remove('cp-idle');
      if (wasIdle) this._emitState();
      clearTimeout(this._hideTimer);
      if (!this._video.paused) {
        this._hideTimer = setTimeout(() => {
          this._closePops(null);
          this.classList.add('cp-idle');
          this._emitState();
        }, 2800);
      }
    }

    _wireInternalControls() {
      const sr = this.shadowRoot;
      this.addEventListener('pointermove', (e) => {
        if (!this._locked && e.pointerType === 'mouse') this._bumpIdle();
      });

      this._centerPlay.addEventListener('click', (e) => {
        e.stopPropagation();
        this.play().catch(() => {});
        this._bumpIdle();
      });

      this._playBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (this.paused) this.play().catch(() => {});
        else this.pause();
        this._bumpIdle();
      });

      this._volBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        this.muted = !this.muted;
        this._showHud(this.muted ? 'Muted' : ('Volume: ' + Math.round(this.volume * 100) + '%'));
        this._syncBarUI();
      });

      this._volSlider.addEventListener('input', (e) => {
        e.stopPropagation();
        this.muted = false;
        this.volume = Number(this._volSlider.value);
        this._syncBarUI();
      });

      this._rwBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const s = this._prefs.skipSec;
        this.fastSeek(Math.max(0, this.currentTime - s));
        this._showRipple('left', '-' + s + 's');
      });

      this._fwBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const s = this._prefs.skipSec;
        this.fastSeek(this.currentTime + s);
        this._showRipple('right', '+' + s + 's');
      });

      const pctFromEvt = (e) => {
        const r = this._prog.getBoundingClientRect();
        return Math.min(1, Math.max(0, (e.clientX - r.left) / Math.max(1, r.width)));
      };
      let dragging = false;
      let dragStartY = 0;
      let dragStartPct = 0;
      this._prog.addEventListener('pointerdown', (e) => {
        e.stopPropagation();
        dragging = true;
        dragStartY = e.clientY;
        this._prog.classList.add('scrubbing');
        this._prog.setPointerCapture?.(e.pointerId);
        const dur = this.duration;
        if (dur > 0) {
          const p = pctFromEvt(e);
          dragStartPct = p;
          this._fillEl.style.width = (p * 100) + '%';
          this._thumbEl.style.left = (p * 100) + '%';
          this._tipEl.textContent = fmtT(p * dur);
          this._tipEl.style.left = (p * 100) + '%';
          this._tipEl.classList.add('show');
          this.currentTime = p * dur;
        }
      });
      this._prog.addEventListener('pointermove', (e) => {
        const dur = this.duration;
        if (dur > 0) {
          let p = pctFromEvt(e);
          if (dragging) {
            const dy = Math.abs(e.clientY - dragStartY);
            if (dy > 45) {
              const fine = dy > 100 ? 0.25 : 0.5;
              p = Math.min(1, Math.max(0, dragStartPct + (p - dragStartPct) * fine));
            } else {
              dragStartPct = p;
            }
            this._fillEl.style.width = (p * 100) + '%';
            this._thumbEl.style.left = (p * 100) + '%';
            this.currentTime = p * dur;
          }
          this._tipEl.textContent = fmtT(p * dur);
          this._tipEl.style.left = (p * 100) + '%';
          this._tipEl.classList.add('show');
        }
      });
      const endDrag = (e) => {
        if (!dragging) return;
        dragging = false;
        this._prog.classList.remove('scrubbing');
        try { this._prog.releasePointerCapture?.(e.pointerId); } catch (_) {}
      };
      this._prog.addEventListener('pointerup', endDrag);
      this._prog.addEventListener('pointercancel', endDrag);
      this._prog.addEventListener('pointerleave', () => {
        if (!dragging) this._tipEl.classList.remove('show');
      });

      this._aspBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const modes = [
          { fit: 'contain', scale: 'scale(1)', label: 'Fit (Original)' },
          { fit: 'cover', scale: 'scale(1)', label: 'Fill (Crop)' },
          { fit: 'fill', scale: 'scale(1)', label: 'Stretch' },
          { fit: 'contain', scale: 'scale(1.25)', label: 'Zoom (125%)' }
        ];
        this._aspectIdx = (this._aspectIdx + 1) % modes.length;
        this._video.style.objectFit = modes[this._aspectIdx].fit;
        this._video.style.transform = modes[this._aspectIdx].scale;
        this._showHud('Aspect: ' + modes[this._aspectIdx].label);
      });

      this._rotBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const host = this.closest('#playerWrapper') || this;
        const isFs = !!(document.fullscreenElement || document.webkitFullscreenElement || host.classList.contains('is-pseudo-fs'));
        if (!isFs) {
          let entered = false;
          if (host.requestFullscreen) {
            try { await host.requestFullscreen(); entered = !!document.fullscreenElement; } catch (_) {}
          }
          if (!entered) host.classList.add('is-pseudo-fs');
        }
        const rot = host.classList.toggle('is-landscape-rot');
        try {
          if (screen.orientation?.lock) {
            await screen.orientation.lock(rot ? 'landscape' : 'portrait');
            host.classList.remove('is-landscape-rot');
          }
        } catch (_) {}
        const nowFs = !!(document.fullscreenElement || document.webkitFullscreenElement || host.classList.contains('is-pseudo-fs'));
        this.classList.toggle('cp-fs', nowFs);
        this._fsBtn.innerHTML = nowFs ? ICO.fsExit : ICO.fs;
        this._showHud(rot ? 'Landscape' : 'Portrait');
      });

      this._pipBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (document.pictureInPictureElement) {
          document.exitPictureInPicture().catch(() => {});
        } else if (typeof this._video.webkitSetPresentationMode === 'function') {
          try {
            const next = this._video.webkitPresentationMode === 'picture-in-picture' ? 'inline' : 'picture-in-picture';
            this._video.webkitSetPresentationMode(next);
          } catch (_) { this._showHud('PiP unavailable'); }
        } else {
          this.requestPictureInPicture().catch(() => this._showHud('PiP unavailable'));
        }
      });

      const flashUnlock = () => {
        this._unlockBtn.classList.add('show');
        clearTimeout(this._unlockHideTimer);
        this._unlockHideTimer = setTimeout(() => this._unlockBtn.classList.remove('show'), 4000);
      };
      this._flashUnlock = flashUnlock;
      this._lockBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        this._locked = true;
        this._closePops(null);
        this.classList.add('cp-locked');
        flashUnlock();
        this._emitState();
        this._showHud('Screen Locked');
      });

      const doUnlock = (e) => {
        e.stopPropagation();
        clearTimeout(this._unlockHideTimer);
        this._locked = false;
        this.classList.remove('cp-locked');
        this._unlockBtn.classList.remove('show');
        this._bumpIdle();
        this._emitState();
        this._showHud('Screen Unlocked');
      };
      this._unlockBtn.addEventListener('pointerdown', (e) => { e.stopPropagation(); });
      this._unlockBtn.addEventListener('click', doUnlock);

      this._fsBtn.addEventListener('click', async (e) => {
        e.stopPropagation();
        const host = this.closest('#playerWrapper') || this;
        try {
          if (document.fullscreenElement || document.webkitFullscreenElement || host.classList.contains('is-pseudo-fs')) {
            if (document.exitFullscreen) await document.exitFullscreen().catch(() => {});
            else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
            host.classList.remove('is-pseudo-fs', 'is-landscape-rot');
            try { screen.orientation?.unlock?.(); } catch (_) {}
          } else {
            let entered = false;
            if (host.requestFullscreen) {
              try { await host.requestFullscreen(); entered = !!document.fullscreenElement; } catch (_) {}
            } else if (host.webkitRequestFullscreen) {
              try { host.webkitRequestFullscreen(); entered = !!document.webkitFullscreenElement; } catch (_) {}
            } else if (typeof this._video.webkitEnterFullscreen === 'function') {
              try { this._video.webkitEnterFullscreen(); entered = true; } catch (_) {}
            }
            if (!entered) host.classList.add('is-pseudo-fs');
            if (this._prefs.autoRotate) {
              try { await screen.orientation?.lock?.('landscape'); } catch (_) {}
            }
          }
        } catch (_) {}
        this._syncFsState();
      });

      this._subFile.addEventListener('change', async (e) => {
        const f = e.target.files && e.target.files[0];
        if (!f) return;
        try {
          const txt = await f.text();
          const vtt = /\.srt$/i.test(f.name) ? srtToVtt(txt) : txt;
          const cues = [];
          const blocks = String(vtt).replace(/\r\n/g, '\n').replace(/\r/g, '\n').split(/\n\n+/);
          const toSec = (ts) => {
            const p = ts.trim().replace(',', '.').split(':').map(Number);
            if (p.length === 3) return p[0] * 3600 + p[1] * 60 + p[2];
            if (p.length === 2) return p[0] * 60 + p[1];
            return 0;
          };
          for (const blk of blocks) {
            const ls = blk.split('\n').map((s) => s.trim()).filter(Boolean);
            const tLineIdx = ls.findIndex((l) => l.includes('-->'));
            if (tLineIdx === -1) continue;
            const [sStr, eStr] = ls[tLineIdx].split('-->');
            const start = toSec(sStr);
            const end = toSec((eStr || '').split(' ')[0]);
            const text = ls.slice(tLineIdx + 1).join('\n').replace(/<[^>]+>/g, '');
            if (text && Number.isFinite(start) && Number.isFinite(end)) cues.push({ start, end, text });
          }
          const idx = this._subTracks.length;
          const langKey = 'ext_' + idx;
          const label = f.name.replace(/\.(srt|vtt)$/i, '');
          this._subTracks.push({
            index: idx, id: idx, sub_index: idx, language: langKey, lang: langKey,
            title: label, label: label, cues: cues, isExt: true, mode: 'showing', active: true
          });
          this.setSubtitleTrack(idx);
          this._showHud('Loaded: ' + f.name);
        } catch (_) {
          this._showHud('Invalid subtitle file');
        }
        e.target.value = '';
      });

      this._audBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        this._closePops(this._audPop);
        this._renderAudPop();
        this._audPop.classList.toggle('open');
      });
      this._subBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        this._closePops(this._subPop);
        this._renderSubPop();
        this._subPop.classList.toggle('open');
      });
      this._spdBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        this._closePops(this._spdPop);
        this._renderSpdPop();
        this._spdPop.classList.toggle('open');
      });
      this._setBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        this._closePops(this._setPop);
        this._renderSetPop();
        this._setPop.classList.toggle('open');
      });
    }

    _wireGesturesAndKeys() {
      let tapAt = 0, tapSide = '', tapAccum = 0;
      let activePtr = null, startX = 0, startY = 0, mode = null, initVal = 0, seekTarget = 0, moved = false;
      let holdTimer = null, holdActive = false, prevRate = 1;

      const clearHold = () => {
        clearTimeout(holdTimer);
        holdTimer = null;
        if (holdActive) {
          holdActive = false;
          this.playbackRate = prevRate;
          this._spdBtn.textContent = prevRate + 'x';
          this._showHud('Speed: ' + prevRate + 'x');
        }
      };

      this.addEventListener('pointerdown', (e) => {
        const _t0 = (e.composedPath && e.composedPath()[0]) || e.target;
        if (_t0 && _t0.closest && _t0.closest('.cp-bar,.cp-pop,.cp-center-play,.cp-unlock')) return;
        if (this._locked) {
          this._flashUnlock?.();
          return;
        }
        activePtr = e.pointerId;
        startX = e.clientX;
        startY = e.clientY;
        mode = null;
        moved = false;
        const rect = this.getBoundingClientRect();
        const relX = (e.clientX - rect.left) / Math.max(1, rect.width);
        initVal = relX < 0.5 ? this._brightness : this.volume;
        seekTarget = this.currentTime;

        if (this._prefs.holdSpeed && !this.paused) {
          clearTimeout(holdTimer);
          holdTimer = setTimeout(() => {
            if (!moved && activePtr === e.pointerId) {
              holdActive = true;
              prevRate = this.playbackRate || 1;
              this.playbackRate = 2;
              this._spdBtn.textContent = '2x';
              this._showHud('2x >> Fast Forward');
            }
          }, 520);
        }
      });

      this.addEventListener('pointermove', (e) => {
        if (this._locked || activePtr !== e.pointerId) return;
        const dx = e.clientX - startX;
        const dy = e.clientY - startY;
        if (!mode && (Math.abs(dx) > 16 || Math.abs(dy) > 16)) {
          moved = true;
          clearTimeout(holdTimer);
          if (holdActive) return;
          if (!this._prefs.gestures) return;
          mode = Math.abs(dx) > Math.abs(dy) ? 'seek' : 'vert';
        }
        if (!mode || holdActive) return;
        const rect = this.getBoundingClientRect();
        if (mode === 'vert') {
          const delta = (-dy / Math.max(110, rect.height * 0.6)) * 2.2;
          const relX = (startX - rect.left) / Math.max(1, rect.width);
          if (relX < 0.5) {
            this._brightness = Math.min(3.0, Math.max(0.2, initVal + delta));
            this._video.style.filter = 'brightness(' + this._brightness.toFixed(2) + ')';
            const pct = Math.round(this._brightness * 100);
            this._showMeter('left', (pct / 300) * 100, pct + '%');
          } else {
            this.muted = false;
            this.volume = Math.min(3.0, Math.max(0, initVal + delta));
            const pct = Math.round(this.volume * 100);
            this._showMeter('right', (pct / 300) * 100, pct + '%');
            this._scheduleBarSync();
          }
        } else if (mode === 'seek' && this.duration > 0) {
          const offset = (dx / Math.max(200, rect.width)) * Math.min(180, this.duration * 0.35);
          seekTarget = Math.min(this.duration, Math.max(0, this.currentTime + offset));
          const diff = Math.round(seekTarget - this.currentTime);
          this._showHud(fmtT(seekTarget) + ' (' + (diff >= 0 ? '+' : '') + diff + 's)');
          const pct = Math.min(100, Math.max(0, (seekTarget / this.duration) * 100));
          this._fillEl.style.width = pct + '%';
          this._thumbEl.style.left = pct + '%';
        }
      });

      const endPtr = (e) => {
        if (activePtr !== e.pointerId) return;
        activePtr = null;
        const wasHold = holdActive;
        clearHold();
        if (this._locked) return;
        if (wasHold) { moved = false; mode = null; return; }
        if (mode === 'seek' && moved) {
          this.fastSeek(seekTarget);
        } else if (!moved && !(((e.composedPath && e.composedPath()[0]) || e.target)?.closest?.('.cp-bar,.cp-pop,.cp-center-play,.cp-unlock'))) {
          const now = Date.now();
          const rect = this.getBoundingClientRect();
          const relX = (e.clientX - rect.left) / Math.max(1, rect.width);
          const side = relX < 0.38 ? 'left' : (relX > 0.62 ? 'right' : 'center');
          if (this._prefs.doubleTap && now - tapAt < 320 && side === tapSide) {
            tapAt = now;
            const s = this._prefs.skipSec;
            if (side === 'left') {
              tapAccum += s;
              this.fastSeek(Math.max(0, this.currentTime - s));
              this._showRipple('left', '-' + tapAccum + 's');
            } else if (side === 'right') {
              tapAccum += s;
              this.fastSeek(this.currentTime + s);
              this._showRipple('right', '+' + tapAccum + 's');
            } else {
              tapAt = 0; tapAccum = 0;
              if (this.paused) this.play().catch(() => {});
              else this.pause();
            }
          } else {
            tapAt = now;
            tapSide = side;
            tapAccum = 0;
            if (this.classList.contains('cp-idle')) this._bumpIdle();
            else if (!this.paused) {
              this._closePops(null);
              this.classList.add('cp-idle');
              this._emitState();
            }
          }
        }
        mode = null;
      };
      this.addEventListener('pointerup', endPtr);
      this.addEventListener('pointercancel', endPtr);

      this._handleKey = (e) => {
        if (this._locked) return;
        e.stopPropagation();
        const k = e.key.toLowerCase();
        if (k === ' ' || k === 'k') { e.preventDefault(); if (this.paused) this.play().catch(() => {}); else this.pause(); }
        else if (k === 'arrowleft' || k === 'j') { e.preventDefault(); this.fastSeek(Math.max(0, this.currentTime - this._prefs.skipSec)); this._showRipple('left', '-' + this._prefs.skipSec + 's'); }
        else if (k === 'arrowright' || k === 'l') { e.preventDefault(); this.fastSeek(this.currentTime + this._prefs.skipSec); this._showRipple('right', '+' + this._prefs.skipSec + 's'); }
        else if (k === 'arrowup') { e.preventDefault(); this.muted = false; this.volume = Math.min(3, this.volume + 0.1); const vp = Math.round(this.volume * 100); this._showMeter('right', (vp / 300) * 100, vp + '%'); this._scheduleBarSync(); }
        else if (k === 'arrowdown') { e.preventDefault(); this.volume = Math.max(0, this.volume - 0.1); const vp = Math.round(this.volume * 100); this._showMeter('right', (vp / 300) * 100, vp + '%'); this._scheduleBarSync(); }
        else if (k === 'm') { e.preventDefault(); this.muted = !this.muted; this._showHud(this.muted ? 'Muted' : 'Unmuted'); }
        else if (k === 'f') { e.preventDefault(); this._fsBtn.click(); }
        else if (k === 'r') { e.preventDefault(); this._rotBtn.click(); }
        else if (k === 'c') {
          e.preventDefault();
          const subs = this.getSubtitleTracks();
          if (subs.length) {
            const next = this._activeSubIdx === null ? 0 : (this._activeSubIdx + 1 >= subs.length ? null : this._activeSubIdx + 1);
            this.setSubtitleTrack(next);
            this._showHud(next === null ? 'Subtitles: Off' : ('Sub: ' + subs[next].label));
          }
        } else if (k === ',' || k === '<') { e.preventDefault(); this.pause(); this.fastSeek(Math.max(0, this.currentTime - 1 / 30)); this._showHud('-1 Frame'); }
        else if (k === '.' || k === '>') { e.preventDefault(); this.pause(); this.fastSeek(this.currentTime + 1 / 30); this._showHud('+1 Frame'); }
        else if (/^[0-9]$/.test(k) && this.duration > 0) {
          e.preventDefault();
          this.fastSeek(this.duration * (Number(k) / 10));
          this._showHud((Number(k) * 10) + '%');
        }
      };
      this.addEventListener('keydown', this._handleKey);
    }

    _syncBarUI() {
      const cur = Math.floor(this.currentTime || 0);
      const dur = Math.floor(this.duration || 0);
      const paused = this.paused;
      const muted = this.muted || this.volume === 0;
      const vol = this.volume;

      if (this._lastUi.paused !== paused) {
        this._lastUi.paused = paused;
        this._playBtn.innerHTML = paused ? ICO.play : ICO.pause;
      }
      if (this._lastUi.muted !== muted || Math.abs(this._lastUi.vol - vol) > 0.02) {
        this._lastUi.muted = muted;
        this._lastUi.vol = vol;
        this._volBtn.innerHTML = muted ? ICO.muted : (vol < 0.45 ? ICO.volLow : ICO.vol);
        this._volSlider.value = muted ? 0 : vol;
      }
      if (this._lastUi.cur !== cur || this._lastUi.dur !== dur) {
        this._lastUi.cur = cur;
        this._lastUi.dur = dur;
        this._timeEl.textContent = fmtT(cur) + ' / ' + (dur > 0 ? fmtT(dur) : '--:--');
      }
      const aLbl = this._audBtn.querySelector('.cp-lbl');
      if (aLbl) aLbl.textContent = this._audioTracks.length > 1 ? ('Audio (' + this._audioTracks.length + ')') : 'Audio';
      const sLbl = this._subBtn.querySelector('.cp-lbl');
      if (sLbl) sLbl.textContent = this._subTracks.length > 0 ? ('Sub (' + this._subTracks.length + ')') : 'Sub';

      const realDur = this.duration || 0;
      if (realDur > 0) {
        const pct = Math.min(100, Math.max(0, ((this.currentTime || 0) / realDur) * 100));
        this._fillEl.style.width = pct + '%';
        this._thumbEl.style.left = pct + '%';
        let bEnd = 0;
        const b = this._video.buffered;
        if (b && b.length) {
          bEnd = b.end(b.length - 1);
        } else if (this._video.player) {
          try {
            if (typeof this._video.player.getCachedTimeRanges === 'function') {
              const ranges = this._video.player.getCachedTimeRanges() || [];
              if (ranges.length) bEnd = ranges[ranges.length - 1].end || 0;
            }
            if (!bEnd && typeof this._video.player.getBufferedTime === 'function') {
              bEnd = (this.currentTime || 0) + (this._video.player.getBufferedTime() || 0);
            }
          } catch (_) {}
        }
        if (bEnd > 0) {
          const bPct = Math.min(100, Math.max(0, (bEnd / realDur) * 100));
          if (Math.abs(this._lastUi.buf - bPct) > 0.4) {
            this._lastUi.buf = bPct;
            this._bufEl.style.width = bPct + '%';
          }
        }
      }
    }

    _effectiveSubDelay() {
      return (this._subDelay || 0) - (this._remuxMode ? (this._remuxOffset || 0) : 0);
    }
    _applySubDelayToTrack(track, deltaSec) {
      if (!track || !track.cues) return;
      for (let i = 0; i < track.cues.length; i++) {
        const c = track.cues[i];
        if (c._origStart == null) { c._origStart = c.startTime; c._origEnd = c.endTime; }
        c.startTime = Math.max(0, c._origStart + deltaSec);
        c.endTime = Math.max(c.startTime + 0.1, c._origEnd + deltaSec);
      }
    }

    _renderAudPop() {
      const tracks = this.getAudioTracks();
      this._audPop.innerHTML = '<div class="cp-pop-title">Audio Tracks</div>';
      if (!tracks.length) {
        const d = document.createElement('div');
        d.style.cssText = 'padding:8px;font-size:12px;color:#94a3b8';
        d.textContent = 'Default Audio';
        this._audPop.appendChild(d);
        return;
      }
      tracks.forEach((tr, i) => {
        const b = document.createElement('button');
        b.type = 'button';
        if (tr.active) b.className = 'act';
        const badge = tr.codec ? (' · ' + tr.codec.toUpperCase()) : '';
        b.innerHTML = '<span>' + (i + 1) + '. ' + tr.label + '<small style="opacity:.65">' + badge + '</small></span>' + (tr.active ? '<span>✓</span>' : '');
        b.onclick = (e) => {
          e.stopPropagation();
          this._manualAudioForCode = this._shortCode || '1';
          this.setAudioTrack(tr.id != null ? tr.id : i);
          this._showHud('Audio: ' + tr.label);
          this._audPop.classList.remove('open');
        };
        this._audPop.appendChild(b);
      });
    }

    _renderSubPop() {
      const tracks = this.getSubtitleTracks();
      this._subPop.innerHTML = '<div class="cp-pop-title"><span>Subtitles</span><button type="button" class="cp-mini-btn cp-load-sub">+ Load .SRT/.VTT</button></div>';
      this._subPop.querySelector('.cp-load-sub').onclick = (e) => {
        e.stopPropagation();
        this._subFile.click();
      };
      const off = document.createElement('button');
      off.type = 'button';
      if (this._activeSubIdx === null) off.className = 'act';
      off.innerHTML = '<span>Off</span>' + (this._activeSubIdx === null ? '<span>✓</span>' : '');
      off.onclick = (e) => {
        e.stopPropagation();
        this.setSubtitleTrack(null);
        this._showHud('Subtitles: Off');
        this._subPop.classList.remove('open');
      };
      this._subPop.appendChild(off);
      tracks.forEach((tr, i) => {
        const b = document.createElement('button');
        b.type = 'button';
        if (tr.active) b.className = 'act';
        b.innerHTML = '<span>' + (i + 1) + '. ' + tr.label + '</span>' + (tr.active ? '<span>✓</span>' : '');
        b.onclick = (e) => {
          e.stopPropagation();
          this.setSubtitleTrack(tr.id != null ? tr.id : i);
          this._showHud('Sub: ' + tr.label);
          this._subPop.classList.remove('open');
        };
        this._subPop.appendChild(b);
      });
      const syncRow = document.createElement('div');
      syncRow.className = 'cp-pop-row';
      syncRow.innerHTML = '<span style="font-size:11px;color:#94a3b8;font-weight:700">Sync: ' + (this._subDelay >= 0 ? '+' : '') + this._subDelay.toFixed(1) + 's</span>' +
        '<div style="display:flex;gap:4px"><button type="button" class="cp-mini-btn cp-sd-m">-0.5s</button><button type="button" class="cp-mini-btn cp-sd-r">0s</button><button type="button" class="cp-mini-btn cp-sd-p">+0.5s</button></div>';
      syncRow.querySelector('.cp-sd-m').onclick = (e) => { e.stopPropagation(); this._shiftSubDelay(-0.5); this._renderSubPop(); };
      syncRow.querySelector('.cp-sd-r').onclick = (e) => { e.stopPropagation(); this._shiftSubDelay(-this._subDelay); this._renderSubPop(); };
      syncRow.querySelector('.cp-sd-p').onclick = (e) => { e.stopPropagation(); this._shiftSubDelay(0.5); this._renderSubPop(); };
      this._subPop.appendChild(syncRow);
    }

    _shiftSubDelay(delta) {
      this._subDelay = Math.max(-10, Math.min(10, Math.round((this._subDelay + delta) * 10) / 10));
      const eff = this._effectiveSubDelay();
      try { this._video.setAttribute('subtitledelay', String(eff)); } catch (_) {}
      try {
        if (this._video.player && typeof this._video.player.setSubtitleDelay === 'function') {
          this._video.player.setSubtitleDelay(eff);
        }
      } catch (_) {}
      this._showHud('Sub Sync: ' + (this._subDelay >= 0 ? '+' : '') + this._subDelay.toFixed(1) + 's');
    }

    _renderSpdPop() {
      this._spdPop.innerHTML = '<div class="cp-pop-title">Playback Speed</div>';
      [0.25, 0.5, 0.75, 1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4].forEach((r) => {
        const b = document.createElement('button');
        b.type = 'button';
        const act = Math.abs(this.playbackRate - r) < 0.02;
        if (act) b.className = 'act';
        const tag = r === 1 ? ' (Normal)' : (r === 2 ? ' (Fast)' : (r >= 3 ? ' (Super)' : ''));
        b.innerHTML = '<span>' + r + 'x' + tag + '</span>' + (act ? '<span>✓</span>' : '');
        b.onclick = (e) => {
          e.stopPropagation();
          this.playbackRate = r; window.__currentSpeed = r;
          this._spdBtn.textContent = r + 'x';
          this._showHud('Speed: ' + r + 'x');
          this._spdPop.classList.remove('open');
        };
        this._spdPop.appendChild(b);
      });
    }

    _renderSetPop() {
      this._setPop.innerHTML = '<div class="cp-pop-title">Player Settings</div>';
      const qRow = document.createElement('div');
      qRow.className = 'cp-pop-row';
      const curQ = this._prefs.defaultQuality || 'auto';
      qRow.innerHTML = '<span style="font-size:11.5px;color:#e2e8f0;font-weight:700">Quality</span>' +
        '<div style="display:flex;gap:3px">' +
        ['auto', '480p', '720p', '1080p'].map(q => '<button type="button" class="cp-mini-btn' + (curQ === q ? ' act' : '') + '" data-q="' + q + '">' + (q === 'auto' ? 'Auto' : q) + '</button>').join('') +
        '</div>';
      qRow.querySelectorAll('button[data-q]').forEach((qb) => {
        qb.onclick = (e) => {
          e.stopPropagation();
          const q = qb.getAttribute('data-q');
          this._prefs.defaultQuality = q;
          savePrefs(this._prefs);
          try { if (q === 'auto') localStorage.removeItem('ddstream:pref_quality'); else localStorage.setItem('ddstream:pref_quality', q); } catch (_) {}
          this._renderSetPop();
          this._showHud('Default Quality: ' + (q === 'auto' ? 'Auto' : q));
          if (q !== 'auto' && typeof WATCH_GROUPS !== 'undefined' && WATCH_GROUPS[GROUP_INDEX]) {
            const btns = WATCH_GROUPS[GROUP_INDEX].buttons || [];
            const targetIdx = matchQualityIdx(btns, q);
            if (targetIdx !== BUTTON_INDEX) goToGroupButton(GROUP_INDEX, targetIdx);
          }
        };
      });
      this._setPop.appendChild(qRow);

      const lRow = document.createElement('div');
      lRow.className = 'cp-pop-row';
      const lLbl = document.createElement('span');
      lLbl.style.cssText = 'font-size:11.5px;color:#e2e8f0;font-weight:700';
      lLbl.textContent = 'Language';
      const lSel = document.createElement('select');
      lSel.className = 'cp-lang-sel';
      CP_LANG_LIST.forEach(([k, lbl]) => {
        const opt = document.createElement('option');
        opt.value = k; opt.textContent = lbl;
        if ((this._prefs.defaultLang || 'auto') === k) opt.selected = true;
        lSel.appendChild(opt);
      });
      lSel.onclick = (e) => e.stopPropagation();
      lSel.onchange = (e) => {
        e.stopPropagation();
        this._prefs.defaultLang = lSel.value || 'auto';
        savePrefs(this._prefs);
        this._showHud('Default Lang: ' + (lSel.options[lSel.selectedIndex]?.textContent || this._prefs.defaultLang));
        if (this._prefs.defaultLang !== 'auto' && this._audioTracks.length) {
          const matched = matchAudioTrackByLang(this._audioTracks, this._prefs.defaultLang) || this._audioTracks[0];
          if (matched && matched.id !== this._activeAudioIdx) {
            this._manualAudioForCode = '';
            this.setAudioTrack(matched.id);
          }
        }
      };
      lRow.appendChild(lLbl);
      lRow.appendChild(lSel);
      this._setPop.appendChild(lRow);
      const mkBtn = (label, val, onClick) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.innerHTML = '<span>' + label + '</span><span style="color:#ffb26b">' + val + '</span>';
        b.onclick = (e) => { e.stopPropagation(); onClick(); this._renderSetPop(); };
        this._setPop.appendChild(b);
      };
      const szRow = document.createElement('div');
      szRow.className = 'cp-pop-row';
      const szOpts = ['compact', 'standard', 'large', 'full'];
      const curSz = this._prefs.playerSize || (window.innerWidth <= 960 ? 'standard' : 'full');
      szRow.innerHTML = '<span style="font-size:11.5px;color:#e2e8f0;font-weight:700">Player Size: ' + curSz.toUpperCase() + '</span>' +
        '<div style="display:flex;gap:4px"><button type="button" class="cp-mini-btn cp-sz-m">−</button><button type="button" class="cp-mini-btn cp-sz-p">+</button></div>';
      szRow.querySelector('.cp-sz-m').onclick = (e) => {
        e.stopPropagation();
        const idx = Math.max(0, szOpts.indexOf(curSz) - 1);
        this._prefs.playerSize = szOpts[idx];
        this._applyPrefs(); savePrefs(this._prefs); this._renderSetPop();
        this._showHud('Size: ' + szOpts[idx].toUpperCase());
      };
      szRow.querySelector('.cp-sz-p').onclick = (e) => {
        e.stopPropagation();
        const idx = Math.min(szOpts.length - 1, szOpts.indexOf(curSz) + 1);
        this._prefs.playerSize = szOpts[idx];
        this._applyPrefs(); savePrefs(this._prefs); this._renderSetPop();
        this._showHud('Size: ' + szOpts[idx].toUpperCase());
      };
      this._setPop.appendChild(szRow);
      mkBtn('Volume Boost', Math.round(this.volume * 100) + '%', () => {
        const cur = Math.round(this.volume * 100);
        const next = cur < 150 ? 2 : (cur < 250 ? 3 : 1);
        this.muted = false;
        this.volume = next;
        this._scheduleBarSync();
        this._showHud('Volume: ' + (next * 100) + '%');
      });
      mkBtn('Brightness', Math.round(this._brightness * 100) + '%', () => {
        const opts = [1, 1.5, 2, 3, 0.6];
        const curIdx = opts.findIndex((x) => Math.abs(x - this._brightness) < 0.15);
        this._brightness = opts[(curIdx + 1) % opts.length];
        this._video.style.filter = 'brightness(' + this._brightness.toFixed(2) + ')';
        this._showHud('Brightness: ' + Math.round(this._brightness * 100) + '%');
      });
      mkBtn('Seek Interval', this._prefs.skipSec + 's', () => {
        const opts = [5, 10, 15, 30];
        this._prefs.skipSec = opts[(opts.indexOf(this._prefs.skipSec) + 1) % opts.length];
        this._applyPrefs();
        savePrefs(this._prefs);
      });
      mkBtn('Subtitle Size', this._prefs.subSize.toUpperCase(), () => {
        const opts = ['small', 'normal', 'large', 'xl'];
        this._prefs.subSize = opts[(opts.indexOf(this._prefs.subSize) + 1) % opts.length];
        this._applyPrefs();
        savePrefs(this._prefs);
      });
      mkBtn('Subtitle Color', this._prefs.subColor.toUpperCase(), () => {
        const opts = ['white', 'yellow', 'cyan'];
        this._prefs.subColor = opts[(opts.indexOf(this._prefs.subColor) + 1) % opts.length];
        this._applyPrefs();
        savePrefs(this._prefs);
      });
      mkBtn('Subtitle Box', this._prefs.subBg.toUpperCase(), () => {
        const opts = ['dark', 'dim', 'none'];
        this._prefs.subBg = opts[(opts.indexOf(this._prefs.subBg) + 1) % opts.length];
        this._applyPrefs();
        savePrefs(this._prefs);
      });
      mkBtn('Swipe Gestures', this._prefs.gestures ? 'ON' : 'OFF', () => {
        this._prefs.gestures = !this._prefs.gestures;
        savePrefs(this._prefs);
      });
      mkBtn('Double-Tap Seek', this._prefs.doubleTap ? 'ON' : 'OFF', () => {
        this._prefs.doubleTap = !this._prefs.doubleTap;
        savePrefs(this._prefs);
      });
      mkBtn('Hold 2x Speed', this._prefs.holdSpeed ? 'ON' : 'OFF', () => {
        this._prefs.holdSpeed = !this._prefs.holdSpeed;
        savePrefs(this._prefs);
      });
      mkBtn('Auto-Rotate FS', this._prefs.autoRotate ? 'ON' : 'OFF', () => {
        this._prefs.autoRotate = !this._prefs.autoRotate;
        savePrefs(this._prefs);
      });
      mkBtn('Background Play', this._prefs.bgPlay ? 'ON' : 'OFF', () => {
        this._prefs.bgPlay = !this._prefs.bgPlay;
        savePrefs(this._prefs);
      });
      mkBtn('Auto Resume', this._prefs.autoResume ? 'ON' : 'OFF', () => {
        this._prefs.autoResume = !this._prefs.autoResume;
        savePrefs(this._prefs);
      });
      mkBtn('Frame Step', '-1f / +1f', () => {
        this.pause();
        this.fastSeek(this.currentTime + 1 / 30);
        this._showHud('+1 Frame');
      });
      mkBtn('Restart Video', '0:00', () => {
        if (this._shortCode) {
          try { localStorage.removeItem('cp_res_' + this._shortCode); } catch (_) {}
        }
        this.fastSeek(0);
        this._setPop.classList.remove('open');
        this._showHud('Restarted from 0:00');
      });
    }

    _parseSourceInfo(url) {
      const s = String(url || '');
      let baseOrigin = '';
      try { if (/^https?:\/\//i.test(s)) baseOrigin = new URL(s).origin; } catch (_) {}
      const m = s.match(/\/(stream|remux)\/([^/?#]+)/i);
      const shortCode = m ? decodeURIComponent(m[2]) : '';
      const isRemux = !!(m && m[1].toLowerCase() === 'remux');
      let ss = 0, audio = 0;
      try {
        const u = new URL(s, location.origin);
        ss = Math.max(0, Number(u.searchParams.get('ss') || 0));
        audio = Math.max(0, Number(u.searchParams.get('audio') || 0));
      } catch (_) {}
      return { baseOrigin, shortCode, isRemux, ss, audio };
    }

    async _probeTracks(shortCode, baseOrigin) {
      if (!shortCode || shortCode.startsWith('ext_') || this._probedFor === shortCode) return;
      this._probedFor = shortCode;
      try {
        const cache = (window.__serverTracksCache = window.__serverTracksCache || {});
        let data = cache[shortCode];
        if (!data || data.pending) {
          const url = (baseOrigin || '') + '/api/tracks/' + encodeURIComponent(shortCode);
          const r = await fetch(url);
          if (!r.ok) return;
          data = await r.json();
          cache[shortCode] = data;
        }
        if (data && data.pending && (this._probeRetries || 0) < 3) {
          this._probeRetries = (this._probeRetries || 0) + 1;
          this._probedFor = '';
          setTimeout(() => { if (this._shortCode === shortCode) this._probeTracks(shortCode, baseOrigin); }, 1300 * this._probeRetries);
        }
        if (shortCode !== this._shortCode) return;
        if (Number(data.duration) > 0) this._knownDuration = Number(data.duration);

        const aTracks = Array.isArray(data.audio_tracks) ? data.audio_tracks : [];
        if (aTracks.length) {
          this._audioTracks = aTracks.map((t, i) => {
            const idx = t.audio_index != null ? Number(t.audio_index) : i;
            const lang = t.language || '';
            const label = t.label || niceLang(lang) || ('Audio ' + (i + 1));
            return {
              index: i, id: idx, audio_index: idx, language: lang, lang: lang,
              title: t.title || '', label: label, codec: t.codec || '',
              enabled: idx === this._activeAudioIdx, active: idx === this._activeAudioIdx
            };
          });
        }

        const sTracks = Array.isArray(data.subtitle_tracks) ? data.subtitle_tracks : [];
        if (sTracks.length) {
          this._subTracks = sTracks.map((t, i) => {
            const lang = t.language || '';
            const label = t.title || niceLang(lang) || ('Subtitle ' + (i + 1));
            return {
              index: i, id: i, sub_index: i, language: lang, lang: lang,
              title: t.title || '', label: label, codec: t.codec || '',
              mode: this._activeSubIdx === i ? 'showing' : 'disabled',
              active: this._activeSubIdx === i
            };
          });
        }

        this._syncBarUI();
        this.dispatchEvent(new CustomEvent('trackschange', { detail: { audio: this._audioTracks, subtitles: this._subTracks } }));
        if (typeof window.__refreshTrackMenus === 'function') window.__refreshTrackMenus();

        if (this._prefs.defaultLang && this._prefs.defaultLang !== 'auto' && !this._manualAudioForCode && this._audioTracks.length > 0) {
          const matched = matchAudioTrackByLang(this._audioTracks, this._prefs.defaultLang) || this._audioTracks[0];
          if (matched && matched.id !== this._activeAudioIdx) {
            this.setAudioTrack(matched.id);
            this._syncBarUI();
            if (typeof window.__refreshTrackMenus === 'function') window.__refreshTrackMenus();
            this._showHud('Audio: ' + matched.label);
            return;
          }
        }

      } catch (_) {}
    }

    get player() { return (this._video && this._video.player) ? this._video.player : this; }

    _syncNativeTracks() {
      const v = this._video;
      const mpCore = v && v.player;
      try {
        const ma = (mpCore && typeof mpCore.getAudioTracks === 'function' ? mpCore.getAudioTracks() : null)
          || (v && typeof v.getAudioTracks === 'function' ? v.getAudioTracks() : null)
          || (v && typeof v.getAudioLangs === 'function' ? v.getAudioLangs() : null)
          || [];
        if (ma && ma.length) {
          this._audioTracks = ma.map((t, i) => {
            const lang = t.language || t.lang || '';
            return {
              index: i, id: t.id != null ? t.id : i, language: lang, lang: lang,
              label: formatMoviTrackLabel(t.label || t.title || t.name, lang, 'Audio ' + (i + 1)),
              codec: t.codec || '', enabled: !!(t.enabled || t.active), active: !!(t.enabled || t.active)
            };
          });
        }
      } catch (_) {}
      try {
        const ms = (mpCore && typeof mpCore.getSubtitleTracks === 'function' ? mpCore.getSubtitleTracks() : null)
          || (v && typeof v.getSubtitleTracks === 'function' ? v.getSubtitleTracks() : null)
          || (v && typeof v.getSubtitleLangs === 'function' ? v.getSubtitleLangs() : null)
          || [];
        if (ms && ms.length) {
          const extSubs = (this._subTracks || []).filter((t) => t.isExt);
          this._subTracks = ms.map((t, i) => {
            const lang = t.language || t.lang || '';
            return {
              index: i, id: t.id != null ? t.id : i, language: lang, lang: lang,
              label: formatMoviTrackLabel(t.label || t.title || t.name, lang, 'Subtitle ' + (i + 1)),
              mode: (t.active || t.mode === 'showing') ? 'showing' : 'disabled',
              active: !!(t.active || t.mode === 'showing'),
              moviNative: true
            };
          }).concat(extSubs.map((t, j) => Object.assign({}, t, { index: ms.length + j, id: ms.length + j })));
        }
      } catch (_) {}
      if (this._audioTracks.length) {
        if (!this._audioTracks.some((t) => t.id === this._activeAudioIdx)) {
          this._activeAudioIdx = this._audioTracks[0].id;
        }
        this._audioTracks.forEach((t) => {
          t.enabled = (t.id === this._activeAudioIdx || t.index === this._activeAudioIdx);
          t.active = t.enabled;
        });
        if (this._prefs.defaultLang && this._prefs.defaultLang !== 'auto' && !this._manualAudioForCode && this._audioTracks.length > 1) {
          const matched = matchAudioTrackByLang(this._audioTracks, this._prefs.defaultLang) || this._audioTracks[0];
          if (matched && matched.id !== this._activeAudioIdx) {
            this.setAudioTrack(matched.id);
          }
        }
        this._syncBarUI();
        this.dispatchEvent(new Event('trackschange'));
        if (typeof window.__refreshTrackMenus === 'function') window.__refreshTrackMenus();
      }
    }

    getAudioTracks() { return this._audioTracks.map((t) => Object.assign({}, t)); }

    setAudioTrack(id) {
      const idx = Math.max(0, Number(id) || 0);
      this._activeAudioIdx = idx;
      this._audioTracks.forEach((t) => {
        t.enabled = (t.id === idx || t.index === idx);
        t.active = t.enabled;
      });
      const v = this._video;
      const mpCore = v && v.player;
      const targetTrack = this._audioTracks.find((t) => t.id === idx || t.index === idx);
      let ok = false;
      try {
        if (mpCore && typeof mpCore.selectAudioTrack === 'function') ok = mpCore.selectAudioTrack(idx) !== false;
        else if (v && typeof v.selectAudioTrack === 'function') ok = v.selectAudioTrack(idx) !== false;
        else if (v && typeof v.setAudioTrack === 'function') { v.setAudioTrack(idx); ok = true; }
        if (!ok && targetTrack && targetTrack.language && v && typeof v.selectAudioLang === 'function') {
          ok = v.selectAudioLang(targetTrack.language) !== false;
        }
      } catch (_) {}
      if (ok) this.dispatchEvent(new CustomEvent('audiotrackchange', { detail: { trackId: idx } }));
      return ok;
    }

    selectAudioTrack(id) { return this.setAudioTrack(id); }

    getSubtitleTracks() { return this._subTracks.map((t) => Object.assign({}, t)); }

    setSubtitleTrack(id) {
      const v = this._video;
      const mpCore = v && v.player;
      if (id === null || id === undefined || Number(id) < 0) {
        this._activeSubIdx = null;
        this._subTracks.forEach((t) => { t.mode = 'disabled'; t.active = false; });
        try {
          if (mpCore && typeof mpCore.selectSubtitleTrack === 'function') mpCore.selectSubtitleTrack(null);
          else if (v && typeof v.selectSubtitleLang === 'function') v.selectSubtitleLang(null);
          else if (v && typeof v.setSubtitleTrack === 'function') v.setSubtitleTrack(null);
        } catch (_) {}
        this.dispatchEvent(new CustomEvent('subtitletrackchange', { detail: { trackId: null } }));
        return true;
      }
      const idx = Math.max(0, Number(id) || 0);
      this._activeSubIdx = idx;
      this._subTracks.forEach((t) => {
        const hit = (t.id === idx || t.index === idx);
        t.mode = hit ? 'showing' : 'disabled';
        t.active = hit;
      });
      const trMeta = this._subTracks.find((t) => t.id === idx || t.index === idx) || {};
      try {
        if (trMeta.isExt && trMeta.cues && mpCore && typeof mpCore.appendSubtitleCues === 'function') {
          mpCore.appendSubtitleCues(trMeta.language || 'ext', trMeta.label || 'External', trMeta.cues);
          if (typeof v.selectSubtitleLang === 'function') v.selectSubtitleLang(trMeta.language || 'ext');
        } else if (mpCore && typeof mpCore.selectSubtitleTrack === 'function') {
          mpCore.selectSubtitleTrack(idx);
        } else if (v && typeof v.selectSubtitleTrack === 'function') {
          v.selectSubtitleTrack(idx);
        } else if (trMeta.language && v && typeof v.selectSubtitleLang === 'function') {
          v.selectSubtitleLang(trMeta.language);
        } else if (v && typeof v.setSubtitleTrack === 'function') {
          v.setSubtitleTrack(idx);
        }
      } catch (_) {}
      this.dispatchEvent(new CustomEvent('subtitletrackchange', { detail: { trackId: idx } }));
      return true;
    }

    selectSubtitle(id) { return this.setSubtitleTrack(id); }
    setTextTrack(id) { return this.setSubtitleTrack(id); }

    get mediaInfo() {
      return { duration: this.duration, audioTracks: this.getAudioTracks(), subtitleTracks: this.getSubtitleTracks() };
    }
    get audioTrack() { return this._activeAudioIdx; }
    set audioTrack(v) { this.setAudioTrack(v); }
    get subtitleTrack() { return this._activeSubIdx == null ? -1 : this._activeSubIdx; }
    set subtitleTrack(v) { this.setSubtitleTrack(v); }
    get textTrack() { return this.subtitleTrack; }
    set textTrack(v) { this.setSubtitleTrack(v); }

    get src() { return this._src || this._video.currentSrc || this._video.src || ''; }
    set src(val) {
      const next = String(val || '');
      if (!next) return;
      const info = this._parseSourceInfo(next);
      this._src = next;
      if (!info.isRemux) this._directSrc = next;
      if (info.shortCode && info.shortCode !== this._shortCode) { this._manualAudioForCode = ''; this._probeRetries = 0; }
      this._shortCode = info.shortCode || this._shortCode;
      this._baseOrigin = info.baseOrigin || this._baseOrigin;
      this._remuxMode = info.isRemux;
      this._remuxOffset = info.ss || 0;
      this._activeAudioIdx = info.audio || 0;
      this._autoRemuxAttempted = false;
      if (this._isMovi) {
        if (this.hasAttribute('sw')) this._video.setAttribute('sw', '');
        else this._video.removeAttribute('sw');
      }
      this._video.src = next;
    }

    get currentTime() {
      const v = this._video;
      if (!v) return 0;
      const t = Number(v.currentTime);
      if (Number.isFinite(t) && t >= 0) return t;
      if (v.player && typeof v.player.getCurrentTime === 'function') return Number(v.player.getCurrentTime()) || 0;
      return 0;
    }
    set currentTime(val) {
      const t = Math.max(0, Number(val) || 0);
      const v = this._video;
      if (!v) return;
      if (typeof v.seek === 'function') {
        try { Promise.resolve(v.seek(t)).catch(() => {}); return; } catch (_) {}
      }
      if (v.player && typeof v.player.seek === 'function') {
        try { Promise.resolve(v.player.seek(t)).catch(() => {}); return; } catch (_) {}
      }
      try { v.currentTime = t; } catch (_) {}
    }
    fastSeek(val) {
      this.currentTime = val;
    }

    get duration() {
      const v = this._video;
      if (!v) return 0;
      const vd = Number(v.duration);
      if (Number.isFinite(vd) && vd > 0) return vd;
      if (v.player && typeof v.player.getDuration === 'function') {
        const pd = Number(v.player.getDuration());
        if (Number.isFinite(pd) && pd > 0) return pd;
      }
      return this._knownDuration || 0;
    }

    get paused() { return this._video.paused; }
    get ended() { return this._video.ended; }
    get seeking() { return this._video.seeking; }
    get muted() { return this._video.muted; }
    set muted(v) { this._video.muted = !!v; }
    _ensureAudioGain() {
      if (this._gainNode) {
        if (this._audioCtx && this._audioCtx.state === 'suspended') this._audioCtx.resume().catch(() => {});
        return true;
      }
      try {
        const curSrc = this._video.currentSrc || this._video.src || '';
        if (curSrc && !curSrc.startsWith('blob:') && new URL(curSrc, location.href).origin !== location.origin) return false;
        const AC = window.AudioContext || window.webkitAudioContext;
        if (!AC) return false;
        this._audioCtx = new AC();
        const mediaTarget = (this._isMovi && this._video.shadowRoot) ? (this._video.shadowRoot.querySelector('video,audio') || this._video) : this._video;
        const srcNode = this._audioCtx.createMediaElementSource(mediaTarget);
        this._gainNode = this._audioCtx.createGain();
        srcNode.connect(this._gainNode);
        this._gainNode.connect(this._audioCtx.destination);
        if (this._audioCtx.state === 'suspended') this._audioCtx.resume().catch(() => {});
        return true;
      } catch (_) { return false; }
    }
    get volume() { return this._boostVol != null ? this._boostVol : this._video.volume; }
    set volume(v) {
      const val = Math.min(3, Math.max(0, Number(v) || 0));
      this._boostVol = val;
      if (val <= 1) {
        this._video.volume = val;
        if (this._gainNode) this._gainNode.gain.value = 1;
      } else {
        this._video.volume = 1;
        if (this._ensureAudioGain() && this._gainNode) this._gainNode.gain.value = val;
        else this._boostVol = 1;
      }
    }
    get playbackRate() { return this._video.playbackRate; }
    set playbackRate(v) { const r = Number(v) || 1; this._desiredRate = r; this._video.playbackRate = r; }
    get buffered() { return this._video.buffered; }
    get readyState() { return this._video.readyState; }
    get networkState() { return this._video.networkState; }
    get videoWidth() { return this._video.videoWidth; }
    get videoHeight() { return this._video.videoHeight; }
    get error() { return this._video.error; }

    load() { return typeof this._video.load === 'function' ? this._video.load() : undefined; }
    /* MOVI_PLAY_BTN_V158 */
    play() {
      this._userPaused = false;
      const v = this._video;
      if (v && typeof v.play === 'function') return v.play();
      if (v && v.player && typeof v.player.play === 'function') return v.player.play();
      return Promise.resolve();
    }
    pause() {
      this._userPaused = true;
      const v = this._video;
      if (v && typeof v.pause === 'function') return v.pause();
      if (v && v.player && typeof v.player.pause === 'function') return v.player.pause();
      return undefined;
    }
    requestPictureInPicture() {
      return this._video.requestPictureInPicture
        ? this._video.requestPictureInPicture()
        : Promise.reject(new Error('PiP unsupported'));
    }
  }

  customElements.define('custom-player', CustomPlayerElement);
})();

window.__bootMoviPlayer = async function bootMoviPlayer() {
  showLoading();
  try {
    await Promise.all([customElements.whenDefined('movi-player'), customElements.whenDefined('custom-player')]);
    mp.muted = false;
    mp.removeAttribute('muted');
    mp.volume = 1;
    let gotMeta = false;
    const onReady = () => {
      gotMeta = true; hideLoading();
      try {
        if (WATCH_GROUPS && GROUP_INDEX + 1 < WATCH_GROUPS.length) {
          const nBi = preferredButtonForGroup(GROUP_INDEX + 1);
          const nBtn = WATCH_GROUPS[GROUP_INDEX + 1]?.buttons?.[nBi];
          const nCode = extractWatchCode(nBtn && nBtn.url);
          if (nCode && nCode !== SHORT_CODE) {
            fetch('/api/prewarm/' + encodeURIComponent(nCode), { priority: 'low' }).catch(() => {});
            fetch('/api/tracks/' + encodeURIComponent(nCode), { priority: 'low' }).catch(() => {});
            window.__ottPrewarmNext = nCode;
          }
        }
      } catch (_) {}
    };
    mp.addEventListener('loadedmetadata', onReady, { once: true });
    mp.addEventListener('loadeddata', onReady, { once: true });
    mp.addEventListener('canplay', onReady, { once: true });
    let initialSrc = STREAM_URL;

    /* MOVI_V157 */
    if (mp.src !== initialSrc) mp.src = initialSrc;
    if (typeof mp.load === 'function') { try { mp.load(); } catch (_) {} }
    setTimeout(() => {
      if (!gotMeta) {
        syncPlayUI();
        showToast('Still buffering stream…');
      }
    }, 12000);
    setTimeout(() => {
      if (!gotMeta) { hideLoading(); syncPlayUI(); }
    }, 25000);
    (typeof mp.play === 'function' ? mp.play() : null)?.catch(() => {
      try {
        mp.muted = true;
        const p2 = mp.play && mp.play();
        if (p2 && p2.then) {
          p2.then(() => {
            showToast('Playing muted — tap video to unmute');
            const unmuteOnce = () => { forceUnmuteActive(); };
            wrapper.addEventListener('pointerdown', unmuteOnce, { once: true, capture: true });
          }).catch(() => {
            mp.muted = false;
            syncPlayUI();
            hideLoading();
          });
        }
      } catch (_) {
        mp.muted = false;
        syncPlayUI();
        hideLoading();
      }
    });
  } catch (_) {
    hideLoading();
    showToast('HITLER YT Player failed to load — tap Retry or use External Player');
  }
};
window.__bootMoviPlayer();
</script>`;

  return renderBaseLayout({
    title: `${file.filename || 'Watch'} · HITLER YT`,
    headExtra,
    content,
  });
}







const SHORTENER_HOST = 'hitler-yt.vercel.app';
function requestHost(req) {
  return String(req.headers['x-forwarded-host'] || req.headers.host || '').split(',')[0].trim().toLowerCase().split(':')[0];
}
function isShortenerHost(host) {
  const configured = String(process.env.VERCEL_PROJECT_PRODUCTION_URL || process.env.VERCEL_URL || '').toLowerCase().replace(/^https?:\/\//, '').split('/')[0].split(':')[0];
  return host === SHORTENER_HOST || host === `www.${SHORTENER_HOST}` || Boolean(configured && (host === configured || host === `www.${configured}`)) || host.endsWith('.vercel.app');
}
function isProtectedTitlePath(path) {
  if (typeof path !== 'string') return false;
  let p = path.split('?')[0].split('#')[0].trim();
  if (p.length > 1 && p.endsWith('/')) p = p.slice(0, -1);
  if (!p.startsWith('/') || p.startsWith('//')) return false;
  return (p.startsWith('/title/') && p.length > 7) || p === '/watch' || (p.startsWith('/watch/') && p.length > 7);
}
function parseCookies(req) {
  const out = {};
  for (const part of String(req.headers.cookie || '').split(';')) {
    const i = part.indexOf('=');
    if (i > 0) out[part.slice(0, i).trim()] = decodeURIComponent(part.slice(i + 1).trim());
  }
  return out;
}
async function readFormBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(Buffer.from(chunk));
  return new URLSearchParams(Buffer.concat(chunks).toString('utf8'));
}
function sendKeyPage(res, target, error = '') {
  const safeTarget = escapeHtml(target);
  const encodedTarget = encodeURIComponent(target);
  const safeError = error ? `<p style="color:#f87171;margin-top:14px">${escapeHtml(error)}</p>` : '';
  sendHtml(res, 200, `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Key Verification · HITLER YT</title><style>*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#090d18;color:#f8fafc;font:15px system-ui;padding:20px}main{width:min(420px,100%);padding:28px;border:1px solid #263449;border-radius:18px;background:#111827}h1{font-size:22px}p{color:#aab7ca;font-size:14px}input,button,a{width:100%;display:block;padding:13px;margin-top:12px;border-radius:10px;font:inherit}input{background:#0b1220;border:1px solid #334155;color:white}button{border:0;background:#38bdf8;color:#06111b;font-weight:800;cursor:pointer}a{text-align:center;color:#e2e8f0;border:1px solid #334155;text-decoration:none}</style></head><body><main><h1>🔐 Verify access key</h1><p>Title pages are protected. One valid key unlocks <b>all pages</b> for the admin-configured time (e.g. 4 hours). Enter a key or get a new one.</p><form method="POST" action="/verify-key"><input type="hidden" name="target" value="${safeTarget}"><input name="key" placeholder="Enter access key" required autocomplete="off"><button type="submit">Open title page</button></form><a href="/get-key-start?target=${encodedTarget}">🔑 Get Key</a>${safeError}</main></body></html>`);
}
function isJunkShortUrl(parsed, destination, providerHost) {
  const host = String(parsed.hostname || '').toLowerCase();
  const path = String(parsed.pathname || '').toLowerCase();
  const href = parsed.toString().toLowerCase();

  // Hard rejects: SVG namespaces, static assets, docs, self-destination
  const blockedHosts = new Set([
    'www.w3.org', 'w3.org', 'schema.org', 'example.com', 'example.org',
    'localhost', '127.0.0.1',
  ]);
  if (blockedHosts.has(host)) return true;
  if (host.endsWith('.w3.org')) return true;
  if (path.includes('/2000/svg') || path.endsWith('.svg') || path.endsWith('.ico')) return true;
  if (path.endsWith('.png') || path.endsWith('.jpg') || path.endsWith('.jpeg') || path.endsWith('.gif') || path.endsWith('.webp') || path.endsWith('.css') || path.endsWith('.js') || path.endsWith('.map')) return true;
  if (path.includes('favicon')) return true;
  if (href.includes('xmlns') || href.includes('/svg')) return true;

  // Never treat the landing/destination URL as the short link
  try {
    const dest = new URL(String(destination));
    if (parsed.origin === dest.origin && parsed.pathname === dest.pathname) return true;
    if (path.includes('/get-key')) return true;
  } catch {}

  // Reject if hostname is empty or protocol is not http(s)
  if (!host || !['http:', 'https:'].includes(parsed.protocol)) return true;
  return false;
}

function scoreShortUrlCandidate(parsed, providerHost) {
  const host = String(parsed.hostname || '').toLowerCase();
  const path = String(parsed.pathname || '/');
  let score = 10;
  // Prefer same domain family as the configured shortener API host
  if (providerHost) {
    const ph = providerHost.toLowerCase();
    if (host === ph || host.endsWith('.' + ph) || ph.endsWith('.' + host)) score += 50;
    // Common shortener: API on onrender/com, short domain different
    if (ph.includes('shortlink') && host.includes('short')) score += 20;
  }
  // Prefer short paths typical of shorteners (/abc12)
  if (path.length > 1 && path.length <= 40 && !path.includes('.')) score += 15;
  if (path.split('/').filter(Boolean).length <= 2) score += 5;
  // Prefer https
  if (parsed.protocol === 'https:') score += 3;
  return score;
}



function normalizePlainDestination(destination) {
  let dest = String(destination || '').trim();
  if (!dest) throw new Error('Destination URL is empty');
  // Fully decode if already percent-encoded (avoid double-encoding for Arolinks)
  for (let i = 0; i < 3; i++) {
    try {
      const decoded = decodeURIComponent(dest);
      if (decoded === dest) break;
      dest = decoded;
    } catch { break; }
  }
  dest = dest.replace(/\\\//g, '/').trim();
  if (!/^https?:\/\//i.test(dest)) dest = 'https://' + dest.replace(/^\/+/, '');
  let parsed;
  try { parsed = new URL(dest); } catch {
    throw new Error(`Destination URL is invalid (not a plain absolute URL): ${dest.slice(0, 120)}`);
  }
  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname) {
    throw new Error(`Destination URL is invalid: ${dest.slice(0, 120)}`);
  }
  // Return canonical plain URL (no extra encoding)
  return parsed.toString();
}

async function createVercelShortUrl(provider, destination) {
  // Filestore/Arolinks-style shortlink generator.
  // Critical: pass a PLAIN absolute destination URL; encode it only once in the query string.
  // Arolinks returns {"status":"error","message":["URL is invalid."]} if url is double-encoded or malformed.
  const domainRaw = String(provider.url || '').trim().replace(/\/+$/, '');
  const apiKey = String(provider.api_key || '').trim();
  if (!domainRaw || !apiKey) throw new Error('Shortener domain and API key are required');

  const plainDest = normalizePlainDestination(destination);

  let domain = domainRaw;
  if (!/^https?:\/\//i.test(domain)) domain = 'https://' + domain;
  // Prefer HTTPS for providers
  domain = domain.replace(/^http:\/\//i, 'https://');

  let parsedApi;
  try { parsedApi = new URL(domain); } catch { throw new Error('Invalid shortener API endpoint'); }
  if (!parsedApi.hostname) throw new Error('Invalid shortener API endpoint');

  const providerHost = parsedApi.hostname;
  let basePath = (parsedApi.pathname || '').replace(/\/+$/, '') || '';
  const existingQuery = new URLSearchParams(parsedApi.searchParams);

  // Build GET URLs with single encoding of the plain destination
  const buildEndpoint = (pathSuffix, extra = {}) => {
    const u = new URL(parsedApi.origin);
    u.pathname = pathSuffix || '/';
    for (const [k, v] of existingQuery.entries()) {
      if (k === 'api' || k === 'url' || k === 'format') continue;
      u.searchParams.set(k, v);
    }
    u.searchParams.set('api', apiKey);
    u.searchParams.set('url', plainDest); // URLSearchParams encodes once
    if (extra.format) u.searchParams.set('format', extra.format);
    return u.toString();
  };

  const endpoints = [];
  if (basePath.endsWith('/api') || basePath.endsWith('/st')) {
    endpoints.push(buildEndpoint(basePath));
    endpoints.push(buildEndpoint(basePath, { format: 'json' }));
  } else {
    for (const suffix of ['/api', '/st', basePath || '/']) {
      endpoints.push(buildEndpoint(suffix === '' ? '/' : suffix));
      endpoints.push(buildEndpoint(suffix === '' ? '/' : suffix, { format: 'json' }));
    }
  }
  const unique = [...new Set(endpoints)].slice(0, 8);

  const findShortUrl = (payload, depth = 0) => {
    if (depth > 3 || !payload || typeof payload !== 'object' || Array.isArray(payload)) return null;
    if (payload.status === 'error' || payload.success === false) return null;
    const keys = [
      'shortenedUrl', 'shortened_url', 'short_url', 'short',
      'shortlink', 'shortLink', 'link', 'url', 'output', 'result',
    ];
    for (const key of keys) {
      const candidate = payload[key];
      if (typeof candidate === 'string' && /^https?:\/\//i.test(candidate.trim())) {
        return candidate.trim().replace(/\\\//g, '/');
      }
    }
    for (const key of ['data', 'result', 'shortener', 'response']) {
      const found = findShortUrl(payload[key], depth + 1);
      if (found) return found;
    }
    return null;
  };

  const extractApiError = (data, raw) => {
    if (data && typeof data === 'object') {
      let msg = data.message || data.error || data.detail || data.msg;
      if (Array.isArray(msg)) msg = msg.filter(Boolean).join('; ');
      if (msg) return String(msg).slice(0, 200);
      if (data.status === 'error') return 'Provider status=error (URL may be invalid or blocked)';
    }
    if (raw && raw.length < 300 && !raw.includes('<')) return raw.slice(0, 200);
    return null;
  };

  let lastError = 'No valid short URL returned';
  for (const apiUrl of unique) {
    try {
      const response = await fetch(apiUrl, {
        signal: AbortSignal.timeout(20000),
        redirect: 'manual',
        headers: {
          Accept: 'application/json, text/plain, */*',
          'User-Agent': 'Mozilla/5.0 (compatible; HITLER YT-Shortener/1.0)',
        },
      });
      const raw = (await response.text() || '').trim();
      let data = null;
      try { data = JSON.parse(raw); } catch {}

      // Surface provider error JSON clearly
      if (data && (data.status === 'error' || data.success === false || (data.shortenedUrl === '' && data.message))) {
        const apiErr = extractApiError(data, raw);
        lastError = apiErr || 'Provider rejected the URL';
        // Try next endpoint variant; if all fail, throw with this message
        continue;
      }

      let shortUrl = null;
      if (data && typeof data === 'object') shortUrl = findShortUrl(data);
      if (!shortUrl && /^https?:\/\//i.test(raw) && !raw.includes('<html') && !raw.includes('<!')) {
        shortUrl = raw.split(/\r?\n/)[0].trim().replace(/\\\//g, '/');
      }
      if (!shortUrl) {
        lastError = extractApiError(data, raw) || `Empty/invalid response (HTTP ${response.status})`;
        continue;
      }

      let parsedShort;
      try { parsedShort = new URL(shortUrl); } catch {
        lastError = `Invalid short URL: ${String(shortUrl).slice(0, 80)}`;
        continue;
      }
      if (isJunkShortUrl(parsedShort, plainDest, providerHost)) {
        lastError = `Rejected junk URL: ${parsedShort.toString().slice(0, 80)}`;
        continue;
      }
      return parsedShort.toString();
    } catch (err) {
      lastError = String(err && err.message ? err.message : err);
      continue;
    }
  }

  throw new Error(`Shortener API failed: ${lastError}. Destination used: ${plainDest.slice(0, 120)}`);
}



const _PWA_ICON_192_B64 = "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";
const _PWA_ICON_512_B64 = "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";
const _PWA_SCREENSHOT_WIDE_B64 = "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0MBDbxgAAAA1EMAAAAAI4F75YAnM6evjJcYIxgjGaIxQ4BhTBTAAAAAIYAAAABDAAAAAIIABAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAAAggF0CAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAQwAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAACGAAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAQwAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAAACGAAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAAAAAQwAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAgAAGAABAAAMAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAggAEAAEAAAwAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAAEMAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAAAEMAAAAAhgAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAAIAABgAAAAEMAAAAAhgAAABiBfDz413TNNONbW8SdLo5dNMwRjBGwBih8jGmCmAAAAAQwAAAAJAogH28BGb6/WCJMYIxgjEaIxQ4xlQB7HCBco4VYwRjBGM0Rghdv02gj0A7XKj8WPF6wM1vjGCM4ObPH8CzXyc4XKj5WCnh92rGiDEaIxijMUKBY0wVwA4XHCvlHCvGiDEaIxijMULQ+m2aZjCetIFe7tbO/uzfb69P7jxyHyglnynGiDEaIxijMWKM4QQL4LnDBXIr/FgxRozRGMEYjRFjFMCOGKjrQDFGjNEYwRiNEWMUwAAAAFCKoUsAAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAABAAAMAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAAIIABAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAAIYAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAABDAAAAACGAAAAAQwAAAACGAAAAAQwAAAACCAAQAAQAADAACAAAYAAAABDAAAAAIYAAAAAQwAAAACGAAAAEL6C5yZXxvWkqYmAAAAAElFTkSuQmCC";
const _PWA_SCREENSHOT_NARROW_B64 = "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";
const _PWA_APP_HTML = "<!doctype html>\n<html lang=\"en\">\n<head>\n  <meta charset=\"utf-8\">\n  <meta name=\"viewport\" content=\"width=device-width,initial-scale=1,viewport-fit=cover\">\n  <meta name=\"theme-color\" content=\"#07090e\">\n  <title>Install HITLER YT (HYF) App</title>\n  <link rel=\"manifest\" href=\"/manifest.json\">\n  <link rel=\"icon\" href=\"https://i.imgur.com/Mq3gehr.jpeg\">\n  <link rel=\"apple-touch-icon\" href=\"https://i.imgur.com/Mq3gehr.jpeg\">\n  <style>\n    *{box-sizing:border-box}\n    body{margin:0;min-height:100dvh;background:radial-gradient(120% 80% at 50% 0%,rgba(255,144,0,.16),transparent 55%),#07090e;color:#f8fafc;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;display:flex;align-items:center;justify-content:center;padding:18px}\n    .app-card{width:100%;max-width:540px;background:rgba(15,20,32,.94);backdrop-filter:blur(20px);border:1px solid rgba(255,255,255,.12);border-radius:24px;padding:24px 20px;box-shadow:0 24px 64px rgba(0,0,0,.74)}\n    .app-head{display:flex;align-items:center;gap:16px}\n    .app-logo{width:72px;height:72px;border-radius:20px;object-fit:cover;border:2px solid rgba(255,255,255,.16);background:#0b0f19;flex:0 0 auto;box-shadow:0 10px 28px rgba(0,0,0,.5)}\n    .app-badge{display:inline-flex;align-items:center;gap:6px;padding:3px 10px;border-radius:999px;background:rgba(255,144,0,.16);border:1px solid rgba(255,144,0,.4);color:#ffb26b;font-size:11px;font-weight:800;letter-spacing:.6px;text-transform:uppercase}\n    h1{margin:6px 0 4px;font-size:21px;line-height:1.2}\n    .app-sub{margin:0;color:#94a3b8;font-size:13px}\n    .app-cta{margin-top:18px;display:grid;grid-template-columns:1fr;gap:10px}\n    .app-cta-row{display:grid;grid-template-columns:1fr 1fr;gap:10px}\n    .btn-install{width:100%;height:48px;border:0;border-radius:14px;background:linear-gradient(135deg,#ff3b5c,#ff7a00);color:#fff;font-size:15px;font-weight:800;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px;box-shadow:0 12px 28px rgba(255,122,0,.32);transition:transform .14s ease}\n    .btn-install:active{transform:scale(.97)}\n    .btn-home,.btn-settings{width:100%;height:42px;border-radius:12px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.06);color:#e2e8f0;font-size:13.5px;font-weight:700;text-decoration:none;display:flex;align-items:center;justify-content:center;gap:6px;cursor:pointer}\n    .btn-settings.open{border-color:#ff3b5c;background:rgba(255,144,0,.14);color:#fff}\n    .status-pill{margin-top:12px;padding:10px 14px;border-radius:12px;background:rgba(34,197,94,.12);border:1px solid rgba(34,197,94,.35);color:#86efac;font-size:12.5px;font-weight:700;display:none;text-align:center}\n    .settings-panel{margin-top:14px;padding:16px;border-radius:16px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.12);display:none}\n    .settings-panel.open{display:block}\n    .settings-title{font-size:13.5px;font-weight:800;color:#fff;margin:0 0 12px;display:flex;align-items:center;justify-content:space-between}\n    .set-group{margin-bottom:14px}\n    .set-group:last-child{margin-bottom:0}\n    .set-label{display:block;font-size:11.5px;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:.5px;margin-bottom:8px}\n    .q-pills{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}\n    .q-pill{height:36px;border-radius:10px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:#e2e8f0;font-size:12.5px;font-weight:700;cursor:pointer}\n    .q-pill.active{background:linear-gradient(135deg,#ff3b5c,#ff7a00);border-color:transparent;color:#fff;box-shadow:0 6px 16px rgba(255,122,0,.28)}\n    .lang-select{width:100%;height:42px;border-radius:12px;border:1px solid rgba(255,255,255,.16);background:#0f172a;color:#f8fafc;padding:0 12px;font-size:13.5px;font-weight:600;outline:none}\n    .set-hint{margin:8px 0 0;font-size:11.5px;color:#94a3b8;line-height:1.4}\n    .recent-box{margin-top:16px;display:none}\n    .recent-box h3{margin:0 0 8px;font-size:12.5px;color:#cbd5e1;text-transform:uppercase;letter-spacing:.5px}\n    .recent-list{display:grid;gap:8px}\n    .recent-item{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:10px 12px;border-radius:12px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.09);color:#f8fafc;text-decoration:none;font-size:13px;font-weight:600}\n    .recent-item span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}\n    .recent-play{flex:0 0 auto;padding:4px 10px;border-radius:8px;background:rgba(255,144,0,.18);color:#ffb26b;font-size:11.5px;font-weight:800}\n    .guides{margin-top:16px;display:grid;gap:10px}\n    .guide-box{padding:12px 14px;border-radius:14px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.08)}\n    .guide-box h3{margin:0 0 5px;font-size:13px;color:#fff;display:flex;align-items:center;justify-content:space-between}\n    .guide-box p{margin:0;font-size:12px;color:#cbd5e1;line-height:1.45}\n    .feats{margin-top:14px;display:grid;grid-template-columns:1fr 1fr;gap:8px}\n    .feat{padding:9px 10px;border-radius:10px;background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.07);font-size:11.5px;color:#cbd5e1;font-weight:600}\n  </style>\n</head>\n<body>\n  <div class=\"app-card\">\n    <div class=\"app-head\">\n      <img class=\"app-logo\" src=\"https://i.imgur.com/Mq3gehr.jpeg\" alt=\"HITLER YT\">\n      <div>\n        <span class=\"app-badge\">Shortcut: HYF</span>\n        <h1>HITLER YT</h1>\n        <p class=\"app-sub\">Install app for Android, iOS, Tablet &amp; Desktop</p>\n      </div>\n    </div>\n\n    <div class=\"app-cta\">\n      <button type=\"button\" class=\"btn-install\" id=\"installAppBtn\">📲 Install HYF App Now</button>\n      <div class=\"app-cta-row\">\n        <a class=\"btn-home\" href=\"/\">▶ Open Web Player</a>\n        <button type=\"button\" class=\"btn-settings open\" id=\"toggleSettingsBtn\">⚙️ App Settings</button>\n      </div>\n    </div>\n    <div class=\"status-pill\" id=\"appStatusPill\"></div>\n\n    <div class=\"settings-panel open\" id=\"appSettingsPanel\">\n      <div class=\"settings-title\">\n        <span>⚙️ Default Playback Settings</span>\n        <span id=\"settingsSavedTag\" style=\"font-size:11px;color:#86efac;opacity:0;transition:opacity .2s\">Saved ✓</span>\n      </div>\n      <div class=\"set-group\">\n        <span class=\"set-label\">Default Video Quality</span>\n        <div class=\"q-pills\" id=\"appQualityPills\">\n          <button type=\"button\" class=\"q-pill\" data-q=\"auto\">Auto</button>\n          <button type=\"button\" class=\"q-pill\" data-q=\"480p\">480p</button>\n          <button type=\"button\" class=\"q-pill\" data-q=\"720p\">720p</button>\n          <button type=\"button\" class=\"q-pill\" data-q=\"1080p\">1080p</button>\n        </div>\n      </div>\n      <div class=\"set-group\">\n        <label class=\"set-label\" for=\"appLangSelect\">Default Audio Language</label>\n        <select class=\"lang-select\" id=\"appLangSelect\"><option value=\"auto\">Auto (First Audio Track)</option><option value=\"english\">English</option><option value=\"hindi\">Hindi (हिन्दी)</option><option value=\"telugu\">Telugu (తెలుగు)</option><option value=\"tamil\">Tamil (தமிழ்)</option><option value=\"malayalam\">Malayalam (മലയാളം)</option><option value=\"kannada\">Kannada (ಕನ್ನಡ)</option><option value=\"bengali\">Bengali (বাংলা)</option><option value=\"marathi\">Marathi (मराठी)</option><option value=\"gujarati\">Gujarati (ગુજરાતી)</option><option value=\"punjabi\">Punjabi (ਪੰਜਾਬੀ)</option><option value=\"odia\">Odia (ଓଡ଼ିଆ)</option><option value=\"urdu\">Urdu (اردو)</option><option value=\"assamese\">Assamese (অসমীয়া)</option><option value=\"bhojpuri\">Bhojpuri (भोजपुरी)</option><option value=\"japanese\">Japanese (日本語)</option><option value=\"korean\">Korean (한국어)</option></select>\n        <p class=\"set-hint\">Applies automatically to every video in the app &amp; player. Falls back to the first available language or quality if unavailable.</p>\n      </div>\n    </div>\n\n    <div class=\"recent-box\" id=\"appRecentBox\">\n      <h3>Continue Watching</h3>\n      <div class=\"recent-list\" id=\"appRecentList\"></div>\n    </div>\n\n    <div class=\"feats\">\n      <div class=\"feat\">⚡ Instant Fullscreen Player</div>\n      <div class=\"feat\">🎧 Multi-Audio &amp; Subtitles</div>\n      <div class=\"feat\">🔊 300% Volume &amp; Brightness</div>\n      <div class=\"feat\">📱 Android, iOS &amp; PC Support</div>\n    </div>\n\n    <div class=\"guides\">\n      <div class=\"guide-box\" id=\"guideAndroid\">\n        <h3><span>Android (Chrome / Edge / Brave)</span><span>Recommended</span></h3>\n        <p>Tap <strong>Install HYF App Now</strong> above, or tap browser menu <strong>⋮ → Add to Home screen / Install app</strong>.</p>\n      </div>\n      <div class=\"guide-box\" id=\"guideIos\">\n        <h3><span>iPhone &amp; iPad (Safari)</span><span>iOS</span></h3>\n        <p>Tap the <strong>Share (⎋)</strong> button in Safari, scroll down, and tap <strong>Add to Home Screen</strong> to add <strong>HYF</strong>.</p>\n      </div>\n      <div class=\"guide-box\" id=\"guideDesktop\">\n        <h3><span>Windows / Mac / Linux / Chromebook</span><span>Desktop</span></h3>\n        <p>Tap <strong>Install HYF App Now</strong> above or click the <strong>⊕ Install</strong> icon in your browser address bar.</p>\n      </div>\n    </div>\n  </div>\n\n  <script>\n    if ('serviceWorker' in navigator) {\n      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function(){});\n    }\n    var deferredPrompt = null;\n    var btn = document.getElementById('installAppBtn');\n    var pill = document.getElementById('appStatusPill');\n    var setBtn = document.getElementById('toggleSettingsBtn');\n    var setPanel = document.getElementById('appSettingsPanel');\n    var savedTag = document.getElementById('settingsSavedTag');\n    var langSel = document.getElementById('appLangSelect');\n    var qButtons = document.querySelectorAll('#appQualityPills .q-pill');\n    var isStandalone = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;\n    var ua = navigator.userAgent || '';\n    var isIos = /iPad|iPhone|iPod/.test(ua) && !window.MSStream;\n\n    function loadAppPrefs() {\n      try { return JSON.parse(localStorage.getItem('cp_prefs_v1') || '{}'); } catch (_) { return {}; }\n    }\n    function saveAppPrefs(patch) {\n      var p = loadAppPrefs();\n      Object.keys(patch).forEach(function(k) { p[k] = patch[k]; });\n      try {\n        localStorage.setItem('cp_prefs_v1', JSON.stringify(p));\n        if (patch.defaultQuality !== undefined) {\n          if (patch.defaultQuality === 'auto') localStorage.removeItem('ddstream:pref_quality');\n          else localStorage.setItem('ddstream:pref_quality', patch.defaultQuality);\n        }\n      } catch (_) {}\n      savedTag.style.opacity = '1';\n      clearTimeout(saveAppPrefs._t);\n      saveAppPrefs._t = setTimeout(function() { savedTag.style.opacity = '0'; }, 1400);\n    }\n    function syncAppSettingsUI() {\n      var p = loadAppPrefs();\n      var q = p.defaultQuality || (localStorage.getItem('ddstream:pref_quality') || 'auto');\n      if (['auto','480p','720p','1080p'].indexOf(q) < 0) q = 'auto';\n      qButtons.forEach(function(b) {\n        b.classList.toggle('active', b.getAttribute('data-q') === q);\n      });\n      langSel.value = p.defaultLang || 'auto';\n    }\n    qButtons.forEach(function(b) {\n      b.addEventListener('click', function() {\n        saveAppPrefs({ defaultQuality: b.getAttribute('data-q') });\n        syncAppSettingsUI();\n      });\n    });\n    langSel.addEventListener('change', function() {\n      saveAppPrefs({ defaultLang: langSel.value || 'auto' });\n    });\n    setBtn.addEventListener('click', function() {\n      var open = setPanel.classList.toggle('open');\n      setBtn.classList.toggle('open', open);\n    });\n    syncAppSettingsUI();\n\n    try {\n      var rec = JSON.parse(localStorage.getItem('hyf_recent_watched_v1') || '[]');\n      if (!Array.isArray(rec) || !rec.length) rec = JSON.parse(localStorage.getItem('cp_history_v1') || '[]');\n      if (Array.isArray(rec) && rec.length) {\n        var rBox = document.getElementById('appRecentBox');\n        var rList = document.getElementById('appRecentList');\n        rec.slice(0, 4).forEach(function(item) {\n          if (!item || (!item.href && !item.code)) return;\n          var a = document.createElement('a');\n          a.className = 'recent-item';\n          a.href = item.href || ('/watch/' + encodeURIComponent(item.code));\n          var sp = document.createElement('span');\n          sp.textContent = item.title || item.code || 'Video';\n          var pl = document.createElement('span');\n          pl.className = 'recent-play';\n          pl.textContent = '▶ Play';\n          a.appendChild(sp);\n          a.appendChild(pl);\n          rList.appendChild(a);\n        });\n        if (rList.children.length) rBox.style.display = 'block';\n      }\n    } catch (_) {}\n\n    if (isStandalone) {\n      pill.style.display = 'block';\n      pill.textContent = '✓ HYF App is installed on this device!';\n      btn.textContent = '▶ Open HYF Catalog';\n      btn.onclick = function() { location.href = '/'; };\n    }\n\n    window.addEventListener('beforeinstallprompt', function(e) {\n      e.preventDefault();\n      deferredPrompt = e;\n      btn.textContent = '📲 Install HYF App Now';\n    });\n\n    window.addEventListener('appinstalled', function() {\n      deferredPrompt = null;\n      pill.style.display = 'block';\n      pill.textContent = '✓ HYF App installed! Check your Home Screen / App Drawer.';\n    });\n\n    btn.addEventListener('click', async function() {\n      if (isStandalone) { location.href = '/'; return; }\n      if (deferredPrompt) {\n        deferredPrompt.prompt();\n        var choice = await deferredPrompt.userChoice;\n        if (choice && choice.outcome === 'accepted') {\n          pill.style.display = 'block';\n          pill.textContent = '✓ Installing HYF App...';\n        }\n        deferredPrompt = null;\n      } else if (isIos) {\n        pill.style.display = 'block';\n        pill.textContent = 'On iOS Safari: tap Share (⎋) → Add to Home Screen';\n        document.getElementById('guideIos').style.borderColor = '#ff3b5c';\n      } else {\n        pill.style.display = 'block';\n        pill.textContent = 'Open browser menu (⋮) → Install app / Add to Home screen';\n      }\n    });\n  </script>\n</body>\n</html>";
const _PWA_OFFLINE_HTML = "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>Offline</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#07090e;color:#f5f6fa;font-family:system-ui,sans-serif;text-align:center;padding:24px}.card{max-width:360px;padding:28px;border-radius:16px;background:#121722;border:1px solid rgba(255,255,255,.1)}button{margin-top:16px;padding:10px 18px;border:0;border-radius:10px;background:#8b5cf6;color:#fff;font-weight:700;cursor:pointer}</style></head><body><div class=\"card\"><h2>You are offline</h2><p>Check your internet connection and tap Retry.</p><button onclick=\"location.reload()\">Retry</button></div></body></html>";
const _PWA_MANIFEST_JSON = "{\n  \"id\": \"/\",\n  \"name\": \"HITLER YT\",\n  \"short_name\": \"HYF\",\n  \"description\": \"HITLER YT \\u2014 discover & stream anime, movies, and series.\",\n  \"start_url\": \"/\",\n  \"scope\": \"/\",\n  \"display\": \"standalone\",\n  \"display_override\": [\n    \"window-controls-overlay\",\n    \"standalone\"\n  ],\n  \"orientation\": \"any\",\n  \"dir\": \"ltr\",\n  \"lang\": \"en\",\n  \"background_color\": \"#07090e\",\n  \"theme_color\": \"#07090e\",\n  \"categories\": [\n    \"entertainment\",\n    \"video\"\n  ],\n  \"prefer_related_applications\": false,\n  \"related_applications\": [],\n  \"launch_handler\": {\n    \"client_mode\": \"focus-existing\"\n  },\n  \"edge_side_panel\": {\n    \"preferred_width\": 480\n  },\n  \"share_target\": {\n    \"action\": \"/search\",\n    \"method\": \"GET\",\n    \"params\": {\n      \"title\": \"q\",\n      \"text\": \"q\"\n    }\n  },\n  \"protocol_handlers\": [\n    {\n      \"protocol\": \"web+stream\",\n      \"url\": \"/search?q=%s\"\n    }\n  ],\n  \"icons\": [\n    {\n      \"src\": \"/pwa-icon-192.png\",\n      \"sizes\": \"192x192\",\n      \"type\": \"image/png\",\n      \"purpose\": \"any\"\n    },\n    {\n      \"src\": \"/pwa-icon-512.png\",\n      \"sizes\": \"512x512\",\n      \"type\": \"image/png\",\n      \"purpose\": \"any\"\n    },\n    {\n      \"src\": \"/pwa-icon-512.png\",\n      \"sizes\": \"512x512\",\n      \"type\": \"image/png\",\n      \"purpose\": \"maskable\"\n    },\n    {\n      \"src\": \"https://i.imgur.com/Mq3gehr.jpeg\",\n      \"sizes\": \"512x512\",\n      \"type\": \"image/jpeg\",\n      \"purpose\": \"any\"\n    }\n  ],\n  \"screenshots\": [\n    {\n      \"src\": \"/pwa-screenshot-wide.png\",\n      \"sizes\": \"1280x720\",\n      \"type\": \"image/png\",\n      \"form_factor\": \"wide\",\n      \"label\": \"HITLER YT Home\"\n    },\n    {\n      \"src\": \"/pwa-screenshot-narrow.png\",\n      \"sizes\": \"540x720\",\n      \"type\": \"image/png\",\n      \"form_factor\": \"narrow\",\n      \"label\": \"HITLER YT Mobile\"\n    }\n  ],\n  \"shortcuts\": [\n    {\n      \"name\": \"Search Catalog\",\n      \"short_name\": \"Search\",\n      \"description\": \"Search movies, anime, and series\",\n      \"url\": \"/search\",\n      \"icons\": [\n        {\n          \"src\": \"/pwa-icon-192.png\",\n          \"sizes\": \"192x192\",\n          \"type\": \"image/png\"\n        }\n      ]\n    }\n  ]\n}";
const _PWA_SW_JS = "const CACHE_NAME = 'stream-pwa-v3';\nconst PRECACHE_URLS = ['/offline.html', '/pwa-icon-192.png'];\n\nself.addEventListener('install', (event) => {\n  event.waitUntil(\n    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS)).catch(() => {}).then(() => self.skipWaiting())\n  );\n});\n\nself.addEventListener('activate', (event) => {\n  event.waitUntil(\n    caches.keys()\n      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))\n      .then(() => self.clients.claim())\n  );\n});\n\nself.addEventListener('fetch', (event) => {\n  const req = event.request;\n  if (req.method !== 'GET') return;\n  let url;\n  try { url = new URL(req.url); } catch (_) { return; }\n  if (url.origin !== self.location.origin) return;\n  const p = url.pathname;\n  if (p.startsWith('/api/') || p.startsWith('/stream/') || p.startsWith('/dl/') || p.startsWith('/remux/') || p.startsWith('/probe/') || p.startsWith('/subtitle/')) {\n    return;\n  }\n  if (req.mode === 'navigate') {\n    event.respondWith(\n      fetch(req).catch(() => caches.match('/offline.html'))\n    );\n    return;\n  }\n  if (p === '/pwa-icon-192.png' || p === '/pwa-icon-512.png' || p === '/manifest.json') {\n    event.respondWith(\n      caches.match(req).then((cached) => cached || fetch(req).then((resp) => {\n        if (resp && resp.ok) {\n          const clone = resp.clone();\n          caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});\n        }\n        return resp;\n      }))\n    );\n  }\n});\n";

function renderShortlinkGateHtml(shortUrl, token, target) {
  const safeShort = JSON.stringify(String(shortUrl || ''));
  const safeToken = JSON.stringify(String(token || ''));
  const safeTarget = JSON.stringify(String(target || '/'));
  const safeHref = escapeHtml(String(shortUrl || '#'));
  const safeBack = escapeHtml(String(target || '/'));
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>Opening Verification…</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <script>
    (function(){
      var shortUrl = ${safeShort};
      var tg = window.Telegram && window.Telegram.WebApp;
      var inMiniApp = !!(tg && ((tg.initData && String(tg.initData).length > 0) || (tg.platform && tg.platform !== 'unknown')));
      if (!inMiniApp) {
        window.location.replace(shortUrl);
      }
    })();
  </script>
  <style>
    body{margin:0;min-height:100vh;display:grid;place-items:center;background:#07090e;color:#f5f6fa;font-family:system-ui,-apple-system,sans-serif;padding:20px;text-align:center}
    .card{max-width:420px;width:100%;padding:28px 22px;border-radius:18px;background:#121722;border:1px solid rgba(255,255,255,.12);box-shadow:0 20px 50px rgba(0,0,0,.5)}
    h1{font-size:1.2rem;margin:0 0 10px}
    p{color:#9aa3b5;font-size:.94rem;line-height:1.5;margin:0 0 18px}
    .btn{display:block;width:100%;box-sizing:border-box;padding:13px 16px;border:0;border-radius:12px;font-weight:700;font-size:.96rem;cursor:pointer;text-decoration:none;margin-bottom:10px}
    .btn-primary{background:linear-gradient(135deg,#8b5cf6,#22d3ee);color:#fff}
    .btn-secondary{background:rgba(255,255,255,.08);color:#f5f6fa;border:1px solid rgba(255,255,255,.14)}
    .status{font-size:.84rem;color:#22d3ee;margin-top:8px;min-height:20px}
  </style>
</head>
<body>
  <main class="card">
    <h1>🔐 Verify in Chrome</h1>
    <p>Opening the verification link in Chrome. Complete the step there, then return here to unlock automatically.</p>
    <a id="openChromeBtn" class="btn btn-primary" href="${safeHref}" target="_blank" rel="noopener">🌐 Open in Chrome</a>
    <button id="checkVerifyBtn" class="btn btn-secondary" type="button">✅ I've Verified — Continue</button>
    <a class="btn btn-secondary" href="${safeBack}">← Back</a>
    <div id="verifyStatus" class="status">Launching external browser…</div>
  </main>
  <script>
    (function(){
      var shortUrl = ${safeShort};
      var token = ${safeToken};
      var target = ${safeTarget};
      var tg = window.Telegram && window.Telegram.WebApp;
      var statusEl = document.getElementById('verifyStatus');
      var openBtn = document.getElementById('openChromeBtn');
      var checkBtn = document.getElementById('checkVerifyBtn');

      function launchChrome() {
        try {
          if (tg && typeof tg.openLink === 'function') {
            tg.openLink(shortUrl, { try_instant_view: false });
            if (statusEl) statusEl.textContent = 'Opened in Chrome. Complete verification and return here.';
            return;
          }
        } catch (_) {}
        try {
          if (/Android/i.test(navigator.userAgent || '')) {
            var noScheme = shortUrl.replace(/^https?:\\/\\//i, '');
            var scheme = /^http:/i.test(shortUrl) ? 'http' : 'https';
            var intentUrl = 'intent://' + noScheme + '#Intent;scheme=' + scheme + ';package=com.android.chrome;S.browser_fallback_url=' + encodeURIComponent(shortUrl) + ';end';
            window.location.href = intentUrl;
            return;
          }
        } catch (_) {}
        window.open(shortUrl, '_blank', 'noopener');
      }

      if (openBtn) {
        openBtn.addEventListener('click', function(e){
          e.preventDefault();
          launchChrome();
        });
      }

      var checking = false;
      async function checkStatus(manual) {
        if (checking || !token) return;
        checking = true;
        try {
          var r = await fetch('/api/shortener/status?token=' + encodeURIComponent(token), { cache: 'no-store', credentials: 'include' });
          var d = r.ok ? await r.json() : null;
          if (d && d.verified) {
            var vTok = d.token || token;
            try {
              localStorage.setItem('_ma_sa_token', String(vTok));
              if (d.expires_at) localStorage.setItem('_ma_sa_exp', String(d.expires_at));
            } catch (_) {}
            if (statusEl) statusEl.textContent = '✅ Verified! Unlocking…';
            var nextUrl = d.target || target || '/';
            try {
              var nu = new URL(nextUrl, location.origin);
              if (!nu.searchParams.get('sa')) nu.searchParams.set('sa', vTok);
              nextUrl = nu.pathname + nu.search + nu.hash;
            } catch (_) {
              nextUrl = nextUrl + (nextUrl.indexOf('?') >= 0 ? '&' : '?') + 'sa=' + encodeURIComponent(vTok);
            }
            window.location.replace(nextUrl);
            return;
          }
          if (manual && statusEl) {
            statusEl.textContent = '⏳ Not verified yet — finish the link in Chrome first.';
          }
        } catch (_) {
          if (manual && statusEl) statusEl.textContent = 'Could not check status, try again.';
        } finally {
          checking = false;
        }
      }

      if (checkBtn) {
        checkBtn.addEventListener('click', function(){ checkStatus(true); });
      }

      try {
        if (tg && typeof tg.ready === 'function') tg.ready();
        if (tg && typeof tg.expand === 'function') tg.expand();
      } catch (_) {}

      // Auto-launch Chrome immediately when opened inside Telegram Mini App
      setTimeout(launchChrome, 120);
      setInterval(function(){ if (!document.hidden) checkStatus(false); }, 2500);
      document.addEventListener('visibilitychange', function(){ if (!document.hidden) checkStatus(false); });
      window.addEventListener('focus', function(){ checkStatus(false); });
    })();
  </script>
<script>
(function(){
  if (window.__ottPrewarmBound) return;
  window.__ottPrewarmBound = true;
  const warmed = new Set();
  function prewarmCode(code) {
    if (!code || warmed.has(code)) return;
    warmed.add(code);
    try {
      fetch('/api/prewarm/' + encodeURIComponent(code), { method: 'GET', priority: 'low', keepalive: true }).catch(function(){});
      fetch('/api/tracks/' + encodeURIComponent(code), { method: 'GET', priority: 'low' }).catch(function(){});
    } catch (_) {}
  }
  window.__ottPrewarmCode = prewarmCode;
  function onLinkHover(e) {
    const a = e.target && e.target.closest ? e.target.closest('a[href*="/watch/"]') : null;
    if (!a) return;
    const m = (a.getAttribute('href') || '').match(/\\/watch\\/([A-Za-z0-9_-]{3,64})/);
    if (m) prewarmCode(m[1]);
  }
  document.addEventListener('pointerenter', onLinkHover, true);
  document.addEventListener('touchstart', onLinkHover, { passive: true, capture: true });
})();
</script>
</body>
</html>`;
}

export default async function handler(req, res) {
  try {
    if (req.method === 'OPTIONS') {
      res.setHeader('Access-Control-Allow-Origin', '*');
      res.setHeader('Access-Control-Allow-Methods', 'GET,HEAD,POST,PUT,PATCH,DELETE,OPTIONS');
      res.setHeader('Access-Control-Allow-Headers', 'Range, Content-Type, Authorization, Accept, Origin');
      res.statusCode = 204;
      res.end();
      return;
    }

    const { pathname, search, searchParams } = getRequestPath(req);

    if (pathname === '/manifest.json' || pathname === '/manifest.webmanifest') {
      res.statusCode = 200;
      res.setHeader('Content-Type', 'application/manifest+json; charset=utf-8');
      res.setHeader('Access-Control-Allow-Origin', '*');
      res.setHeader('Cache-Control', 'public, max-age=3600');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      res.setHeader('Content-Length', Buffer.byteLength(_PWA_MANIFEST_JSON));
      res.end(req.method === 'HEAD' ? undefined : _PWA_MANIFEST_JSON);
      return;
    }

    if (pathname === '/sw.js') {
      res.statusCode = 200;
      res.setHeader('Content-Type', 'application/javascript; charset=utf-8');
      res.setHeader('Access-Control-Allow-Origin', '*');
      res.setHeader('Service-Worker-Allowed', '/');
      res.setHeader('Cache-Control', 'no-cache, no-store, must-revalidate');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      res.setHeader('Content-Length', Buffer.byteLength(_PWA_SW_JS));
      res.end(req.method === 'HEAD' ? undefined : _PWA_SW_JS);
      return;
    }

    if (pathname === '/app' || pathname === '/install') {
      res.statusCode = 200;
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader('Cache-Control', 'public, max-age=300');
      res.setHeader('Content-Length', Buffer.byteLength(_PWA_APP_HTML));
      res.end(req.method === 'HEAD' ? undefined : _PWA_APP_HTML);
      return;
    }

    if (pathname === '/offline.html') {
      res.statusCode = 200;
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      res.setHeader('Cache-Control', 'public, max-age=3600');
      res.setHeader('Content-Length', Buffer.byteLength(_PWA_OFFLINE_HTML));
      res.end(req.method === 'HEAD' ? undefined : _PWA_OFFLINE_HTML);
      return;
    }

    if (pathname === '/pwa-screenshot-wide.png' || pathname === '/pwa-screenshot-narrow.png') {
      const buf = Buffer.from(pathname === '/pwa-screenshot-wide.png' ? _PWA_SCREENSHOT_WIDE_B64 : _PWA_SCREENSHOT_NARROW_B64, 'base64');
      res.statusCode = 200;
      res.setHeader('Content-Type', 'image/png');
      res.setHeader('Access-Control-Allow-Origin', '*');
      res.setHeader('Cache-Control', 'public, max-age=604800');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      res.setHeader('Content-Length', buf.length);
      res.end(req.method === 'HEAD' ? undefined : buf);
      return;
    }

    if (pathname === '/pwa-icon-192.png' || pathname === '/pwa-icon-512.png') {
      const buf = Buffer.from(pathname === '/pwa-icon-512.png' ? _PWA_ICON_512_B64 : _PWA_ICON_192_B64, 'base64');
      res.statusCode = 200;
      res.setHeader('Content-Type', 'image/png');
      res.setHeader('Access-Control-Allow-Origin', '*');
      res.setHeader('Cache-Control', 'public, max-age=604800');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      res.setHeader('Content-Length', buf.length);
      res.end(req.method === 'HEAD' ? undefined : buf);
      return;
    }

    if (pathname === '/robots.txt') {
      const body = 'User-agent: *\nAllow: /\n';
      res.statusCode = 200;
      res.setHeader('Content-Type', 'text/plain; charset=utf-8');
      res.setHeader('Cache-Control', 'public, max-age=300');
      res.setHeader('X-Content-Type-Options', 'nosniff');
      res.setHeader('Content-Length', Buffer.byteLength(body));
      res.end(req.method === 'HEAD' ? undefined : body);
      return;
    }


    if (pathname === '/api/health' || pathname === '/health') {
      try {
        const db = await getDatabase();
        await db.command({ ping: 1 });
        const state = await getSettingsState(db, req);
        sendJson(res, 200, {
          status: 'ok',
          database: 'connected',
          database_name: db.databaseName,
          backend_configured: Boolean(state.cloudflare_url),
          ngrok_url: state.cloudflare_url,
        ngrok_url: state.cloudflare_url,
        cloudflare_url: state.cloudflare_url,
          vercel_url: state.vercel_url,
          deployment: 'vercel-website',
        });
      } catch (error) {
        sendJson(res, 503, {
          status: 'degraded',
          database: 'unavailable',
          message: 'Check MONGODB_URI, Atlas network access, and database permissions in Vercel.',
          diagnostic: String(error?.message || error).slice(0, 300),
        });
      }
      return;
    }

    let db;
    try {
      db = await getDatabase();
      await syncVercelWebsiteUrls(req, db);
      await ensureDefaultCategories(db);
      ensureTmdbBackdrops(db).catch(() => {});
    } catch (error) {
      console.error('MongoDB connection error in Vercel:', error);
      if (pathname === '/api/catalog') {
        sendJson(res, 503, {
          error: 'Shared MongoDB unavailable',
          message: 'Set MONGODB_URI in Vercel Environment Variables to the same MongoDB Atlas URI used by your VPS bot.',
          items: [],
        });
        return;
      }
      if (pathname === '/api/categories') {
        sendJson(res, 200, {
          items: [
            { name: 'Movies', slug: 'movies' },
            { name: 'Series', slug: 'series' },
          ],
        });
        return;
      }
      sendJson(res, 503, {
        error: 'Shared database configuration unavailable',
        message: 'Set MONGODB_URI in Vercel to the exact same MongoDB database used by the VPS bot.',
        diagnostic: String(error?.message || error).slice(0, 300),
      });
      return;
    }

    const state = await getSettingsState(db, req);
    const cloudflareUrl = state.cloudflare_url;
    // Prefer DB-stored TMDB key for landscape backfill
    ensureTmdbBackdrops(db, state._raw_map?.tmdb_api_key || process.env.TMDB_API_KEY).catch(() => {});
    const currentHost = requestHost(req);

    // Shortener/access-key workflow is hosted on Vercel so it protects the actual title pages.
    // Get Key must always run on the Vercel website host and redirect the browser
    // straight to the provider's generated shortlink (original short URL).
    function buildSiteAccessCookie(reqObj, tok, maxAgeSec) {
      const isHttps = String((reqObj.headers && reqObj.headers['x-forwarded-proto']) || '').toLowerCase().includes('https') || Boolean(reqObj.socket && reqObj.socket.encrypted);
      const attrs = isHttps ? 'Secure; SameSite=None' : 'SameSite=Lax';
      return `site_access=${encodeURIComponent(tok)}; Max-Age=${Math.max(1, Number(maxAgeSec) || 60)}; Path=/; HttpOnly; ${attrs}`;
    }
    async function findValidAccessKey(tok, nowSec) {
      if (!tok) return null;
      let rec = await db.collection('access_keys').findOne({ token: tok, expires_at: { $gt: nowSec } });
      let foundDb = rec ? db : null;
      if (rec && rec.verified !== false) return { rec, targetDb: db };
      try {
        const client = await getMongoClient();
        for (const name of dbCandidateNames()) {
          if (resolvedDbName && name === resolvedDbName) continue;
          const altDb = client.db(name);
          const altRec = await altDb.collection('access_keys').findOne({ token: tok, expires_at: { $gt: nowSec } });
          if (altRec) {
            if (altRec.verified !== false) return { rec: altRec, targetDb: altDb };
            if (!rec) { rec = altRec; foundDb = altDb; }
          }
        }
      } catch {}
      return rec ? { rec, targetDb: foundDb || db } : null;
    }

    if (pathname === '/api/shortener/resolve' && req.method === 'GET') {
      const target = searchParams.get('target') || '/';
      if (!isProtectedTitlePath(target)) {
        sendJson(res, 200, { authorized: true, url: target });
        return;
      }
      const cfg = await loadShortenerConfig(db);
      const providers = (cfg.shorteners || []).filter((x) => x && x.url && x.api_key);
      if (!isShortenerEnabled(cfg) || !providers.length) {
        sendJson(res, 200, { authorized: true, url: target });
        return;
      }
      const token = (parseCookies(req).site_access || searchParams.get('sa') || req.headers['x-site-access'] || '').trim();
      const now = Math.floor(Date.now() / 1000);
      let authorized = false;
      let validRec = null;
      if (token) {
        const found = await findValidAccessKey(token, now);
        if (found && found.rec && found.rec.verified !== false) {
          authorized = true;
          validRec = found.rec;
        }
      }
      if (authorized && validRec) {
        res.setHeader('Set-Cookie', buildSiteAccessCookie(req, token, validRec.expires_at - now));
        sendJson(res, 200, { authorized: true, url: target, token, expires_at: validRec.expires_at });
        return;
      }
      const provider = providers[Math.floor(Math.random() * providers.length)];
      const newToken = crypto.randomBytes(24).toString('base64url');
      const newKey = crypto.randomBytes(9).toString('base64url');
      const expiry = Math.max(1, Number(cfg.expiry_seconds) || 300);
      const vercelFromEnv = String(process.env.VERCEL_PROJECT_PRODUCTION_URL || process.env.VERCEL_URL || '').replace(/^https?:\/\//i, '').split('/')[0].trim();
      const stateVercel = String(state.vercel_url || '').replace(/^https?:\/\//i, '').split('/')[0].trim();
      const publicHost = stateVercel || vercelFromEnv || currentHost;
      const origin = `https://${publicHost}`.replace(/\/+$/, '');
      const landing = `${origin}/get-key/${newToken}`;
      await db.collection('access_keys').insertOne({
        token: newToken,
        key: newKey,
        target,
        scope: 'site',
        verified: false,
        from_miniapp: searchParams.get('miniapp') === '1' || String(req.headers['user-agent'] || '').toLowerCase().includes('telegram') || String(req.headers['x-requested-with'] || '').toLowerCase().includes('telegram'),
        created_at: now,
        expires_at: now + expiry,
      });
      try {
        const shortUrl = await createVercelShortUrl(provider, landing);
        sendJson(res, 200, { authorized: false, token: newToken, short_url: shortUrl, landing });
      } catch (error) {
        sendJson(res, 502, { authorized: false, error: String(error.message || error).slice(0, 180) });
      }
      return;
    }

    if (pathname === '/api/shortener/status' && req.method === 'GET') {
      const token = (searchParams.get('token') || '').trim();
      const nowTs = Math.floor(Date.now() / 1000);
      if (!token) {
        sendJson(res, 200, { verified: false });
        return;
      }
      const found = await findValidAccessKey(token, nowTs);
      const rec = found && found.rec;
      if (rec && rec.verified !== false) {
        res.setHeader('Set-Cookie', buildSiteAccessCookie(req, token, rec.expires_at - nowTs));
        sendJson(res, 200, {
          verified: true,
          token,
          expires_at: rec.expires_at,
          target: isProtectedTitlePath(rec.target) ? rec.target : '/',
        });
        return;
      }
      sendJson(res, 200, { verified: false });
      return;
    }

    if (pathname === '/get-key-start' && req.method === 'GET') {
      const target = searchParams.get('target') || '';
      if (!isProtectedTitlePath(target)) { sendJson(res, 400, { error: 'Shortener is available only for /title/* pages' }); return; }
      const cfg = await loadShortenerConfig(db);
      const providers = (cfg.shorteners || []).filter((x) => x && x.url && x.api_key);
      if (!isShortenerEnabled(cfg) || !providers.length) {
        sendHtml(res, 503, `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Shortener offline</title></head><body style="background:#090d18;color:#fff;font:16px system-ui;display:grid;place-items:center;min-height:100vh"><main style="max-width:420px;padding:24px"><h1>No shortener configured</h1><p>Enable shorteners in the bot with /shorteners and add at least one provider API URL + key.</p><a href="${escapeHtml(target)}" style="color:#38bdf8">Back to page</a></main></body></html>`);
        return;
      }
      const provider = providers[Math.floor(Math.random() * providers.length)];
      const token = crypto.randomBytes(24).toString('base64url');
      const key = crypto.randomBytes(9).toString('base64url');
      const now = Math.floor(Date.now() / 1000);
      const expiry = Math.max(60, Math.min(86400, Number(cfg.expiry_seconds) || 300));
      // Prefer stable public website origin (plain HTTPS URL for Arolinks)
      const vercelFromEnv = String(process.env.VERCEL_PROJECT_PRODUCTION_URL || process.env.VERCEL_URL || '')
        .replace(/^https?:\/\//i, '')
        .split('/')[0]
        .trim();
      const stateVercel = String(state.vercel_url || '').replace(/^https?:\/\//i, '').split('/')[0].trim();
      const publicHost = stateVercel || vercelFromEnv || currentHost;
      const origin = `https://${publicHost}`.replace(/\/+$/, '');
      const landing = `${origin}/get-key/${token}`;
      // Site-wide key: valid for every /title page until expires_at
      await db.collection('access_keys').insertOne({
        token,
        key,
        target,
        scope: 'site',
        created_at: now,
        expires_at: now + expiry,
      });
      try {
        // Shortlink API: https://provider/api?api=KEY&url=LANDING&format=json
        const shortUrl = await createVercelShortUrl(provider, landing);
        // Final safety: never redirect to junk assets / SVG namespaces
        let safe = false;
        try {
          const parsed = new URL(shortUrl);
          safe = !isJunkShortUrl(parsed, landing, new URL(String(provider.url || 'https://invalid.local')).hostname);
        } catch {}
        if (!safe) {
          throw new Error(`Provider returned an invalid short URL: ${String(shortUrl).slice(0, 120)}`);
        }
        res.setHeader('Cache-Control', 'no-store');
        sendHtml(res, 200, renderShortlinkGateHtml(shortUrl, token, target));
      } catch (error) {
        const detail = String(error.message || error).slice(0, 220);
        sendHtml(res, 502, `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Shortener error</title></head><body style="background:#090d18;color:#fff;font:16px system-ui;display:grid;place-items:center;min-height:100vh"><main style="max-width:440px;padding:24px"><h1>Shortener API failed</h1><p>${escapeHtml(detail)}</p><p>Check /shorteners provider URL (must be the API endpoint) and API key.</p><p>Example API URL: <code style="color:#38bdf8">https://shortlinkgenerator.onrender.com/api</code></p><p>You can open the key page directly:</p><a href="${escapeHtml(landing)}" style="color:#38bdf8">Open key page</a><br><br><a href="${escapeHtml(target)}" style="color:#aab7ca">Back to title</a></main></body></html>`);
      }
      return;
    }
    if (pathname.startsWith('/get-key/') && req.method === 'GET') {
      const token = pathname.slice('/get-key/'.length).replace(/\/+$/, '').trim();
      const nowTs = Math.floor(Date.now() / 1000);
      const found = await findValidAccessKey(token, nowTs);
      const rec = found && found.rec;
      if (!rec) { sendHtml(res, 410, '<h1>Verification expired</h1><p>Return to the page and verify again.</p>'); return; }
      const targetDb = found.targetDb || db;
      await targetDb.collection('access_keys').updateOne({ _id: rec._id }, { $set: { verified: true } });
      const target = isProtectedTitlePath(rec.target) ? rec.target : '/';
      const maBot = String(state.miniapp_bot_username || '').trim().replace(/^@+/, '');
      const shouldRedirectMiniApp = Boolean(maBot && (state.miniapp_force || rec.from_miniapp));
      res.setHeader('Cache-Control', 'no-store');
      res.setHeader('Set-Cookie', buildSiteAccessCookie(req, token, rec.expires_at - nowTs));
      if (shouldRedirectMiniApp) {
        const sep = target.includes('?') ? '&' : '?';
        const targetWithSa = target + sep + 'sa=' + encodeURIComponent(token);
        let payload = 'web';
        const b64 = Buffer.from(targetWithSa, 'utf8').toString('base64url');
        if (b64.length <= 60) {
          payload = 'p_' + b64;
        } else if (token.length <= 58) {
          payload = 'sa_' + token;
          try {
            await db.collection('miniapp_handoffs').insertOne({
              _id: token,
              path: targetWithSa.slice(0, 512),
              created_at: new Date(),
            });
          } catch (_) {}
        } else {
          const code = crypto.randomBytes(4).toString('hex');
          try {
            await db.collection('miniapp_handoffs').insertOne({
              _id: code,
              path: targetWithSa.slice(0, 512),
              created_at: new Date(),
            });
            payload = 'h_' + code;
          } catch (_) {}
        }
        const botUrl = `https://t.me/${encodeURIComponent(maBot)}?start=${encodeURIComponent(payload)}`;
        const tgUrl = `tg://resolve?domain=${encodeURIComponent(maBot)}&start=${encodeURIComponent(payload)}`;
        sendHtml(
          res,
          200,
          `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Verified · Opening Mini App</title><style>*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#07090e;color:#f5f6fa;font-family:system-ui,-apple-system,sans-serif;padding:20px;text-align:center}.card{max-width:400px;width:100%;padding:28px 22px;border-radius:18px;background:#121722;border:1px solid rgba(255,255,255,.12);box-shadow:0 20px 50px rgba(0,0,0,.55)}h1{margin:0 0 8px;font-size:1.3rem}p{margin:0 0 18px;color:#9aa3b5;font-size:.92rem;line-height:1.5}.btn{display:block;width:100%;padding:13px 16px;border-radius:12px;background:linear-gradient(135deg,#8b5cf6,#22d3ee);color:#fff;font-weight:700;text-decoration:none;font-size:.96rem}</style></head><body><main class="card"><h1>✅ Verification Complete</h1><p>Redirecting you back to the Telegram Mini App…</p><a class="btn" href="${escapeHtml(botUrl)}">🚀 Open in Mini App</a></main><script>(function(){var tg=${JSON.stringify(tgUrl)};var web=${JSON.stringify(botUrl)};try{window.location.replace(tg);}catch(_){}setTimeout(function(){window.location.replace(web);},250);})();</script></body></html>`,
          'no-store'
        );
        return;
      }
      res.statusCode = 303;
      res.setHeader('Location', target);
      res.end();
      return;
    }
    if (pathname.startsWith('/key-copied/') && req.method === 'GET') {
      const token = pathname.slice('/key-copied/'.length);
      const now = Math.floor(Date.now()/1000);
      const rec = await db.collection('access_keys').findOne({ token, expires_at: { $gt: now } });
      if (!rec) { sendJson(res, 410, { error: 'Key expired' }); return; }
      res.statusCode = 303; res.setHeader('Set-Cookie', `site_access=${encodeURIComponent(token)}; Max-Age=${Math.max(1,rec.expires_at-now)}; Path=/; HttpOnly; Secure; SameSite=Lax`); res.setHeader('Location', rec.target); res.end(); return;
    }
    if (pathname === '/verify-key' && req.method === 'POST') {
      const form = await readFormBody(req); const target = form.get('target') || ''; const key = form.get('key') || '';
      if (!isProtectedTitlePath(target)) { sendJson(res, 400, { error: 'Invalid title target' }); return; }
      const now = Math.floor(Date.now()/1000);
      // Site-wide: one valid key unlocks every title page until expiry
      const rec = await db.collection('access_keys').findOne({ key, expires_at: { $gt: now } });
      if (!rec) { sendKeyPage(res, target, 'Invalid or expired key. Use Get Key to generate a new one.'); return; }
      res.statusCode = 303;
      res.setHeader('Set-Cookie', `site_access=${encodeURIComponent(rec.token)}; Max-Age=${Math.max(1, rec.expires_at - now)}; Path=/; HttpOnly; Secure; SameSite=Lax`);
      res.setHeader('Location', target);
      res.end();
      return;
    }

    // Gate GET/HEAD /title/* and /watch* routes when shortener is enabled.
    // If not verified, generate a shortlink and redirect directly to it.
    if (isProtectedTitlePath(pathname) && ['GET', 'HEAD'].includes(req.method)) {
      const cfg = await loadShortenerConfig(db);
      const providers = (cfg.shorteners || []).filter((x) => x && x.url && x.api_key);
      if (isShortenerEnabled(cfg) && providers.length) {
        const target = pathname + (search || '');
        const token = (parseCookies(req).site_access || searchParams.get('sa') || req.headers['x-site-access'] || '').trim();
        const now = Math.floor(Date.now() / 1000);
        let authorized = false;
        if (token) {
          const found = await findValidAccessKey(token, now);
          if (found && found.rec && found.rec.verified !== false) {
            authorized = true;
            if (!parseCookies(req).site_access) {
              res.setHeader('Set-Cookie', buildSiteAccessCookie(req, token, found.rec.expires_at - now));
            }
          }
        }
        if (!authorized) {
          const provider = providers[Math.floor(Math.random() * providers.length)];
          const newToken = crypto.randomBytes(24).toString('base64url');
          const newKey = crypto.randomBytes(9).toString('base64url');
          const expiry = Math.max(1, Number(cfg.expiry_seconds) || 300);
          const vercelFromEnv = String(process.env.VERCEL_PROJECT_PRODUCTION_URL || process.env.VERCEL_URL || '').replace(/^https?:\/\//i, '').split('/')[0].trim();
          const stateVercel = String(state.vercel_url || '').replace(/^https?:\/\//i, '').split('/')[0].trim();
          const publicHost = stateVercel || vercelFromEnv || currentHost;
          const origin = `https://${publicHost}`.replace(/\/+$/, '');
          const landing = `${origin}/get-key/${newToken}`;
          await db.collection('access_keys').insertOne({
            token: newToken,
            key: newKey,
            target,
            scope: 'site',
            verified: false,
            from_miniapp: searchParams.get('miniapp') === '1' || (search || '').toLowerCase().includes('tgwebapp') || String(req.headers['user-agent'] || '').toLowerCase().includes('telegram') || String(req.headers['x-requested-with'] || '').toLowerCase().includes('telegram'),
            created_at: now,
            expires_at: now + expiry,
          });
          try {
            const shortUrl = await createVercelShortUrl(provider, landing);
            res.setHeader('Cache-Control', 'no-store');
            const ua = String(req.headers['user-agent'] || '').toLowerCase();
            const xrw = String(req.headers['x-requested-with'] || '').toLowerCase();
            const isMiniAppReq = searchParams.get('miniapp') === '1' || (search || '').toLowerCase().includes('tgwebapp') || ua.includes('telegram') || xrw.includes('telegram');
            if (req.method !== 'HEAD' && isMiniAppReq) {
              sendHtml(res, 200, renderShortlinkGateHtml(shortUrl, newToken, target));
            } else {
              res.statusCode = 302;
              res.setHeader('Location', shortUrl);
              res.end();
            }
          } catch (error) {
            const detail = String(error.message || error).slice(0, 220);
            sendHtml(res, 502, `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Verification Error</title></head><body style="background:#090d18;color:#fff;font:16px system-ui;display:grid;place-items:center;min-height:100vh"><main style="max-width:440px;padding:24px"><h1>Shortener API failed</h1><p>${escapeHtml(detail)}</p><a href="${escapeHtml(target)}" style="color:#38bdf8">Try Again</a></main></body></html>`);
          }
          return;
        }
      }
    }

    if (req.method === 'GET' && pathname === '/api/catalog') {
      const query = { published: true };
      const category = (searchParams.get('category') || '').trim().slice(0, 60);
      const q = (searchParams.get('q') || '').trim().slice(0, 100);
      if (category) query.category_slugs = category;
      if (q) {
        const safe = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        query.$or = [
          { title: { $regex: safe, $options: 'i' } },
          { overview: { $regex: safe, $options: 'i' } },
          { genres: { $regex: safe, $options: 'i' } },
        ];
      }
      const rawItems = await db
        .collection('catalog_pages')
        .find(query, { projection: { _id: 0, overview: 0, groups: 0 } })
        .sort({ updated_at: -1, created_at: -1 })
        .limit(100)
        .toArray();
      const items = rawItems.map((item) => serializeCatalogDoc(item, cloudflareUrl));
      sendJson(res, 200, { items, cloudflare_url: cloudflareUrl });
      return;
    }

    if (req.method === 'GET' && pathname === '/api/categories') {
      const rawItems = await db
        .collection('catalog_categories')
        .find({}, { projection: { _id: 0 } })
        .sort({ name: 1 })
        .toArray();
      const items = rawItems.length
        ? rawItems.map((c) => ({ name: c.name, slug: c.slug }))
        : [
            { name: 'Movies', slug: 'movies' },
            { name: 'Series', slug: 'series' },
          ];
      sendJson(res, 200, { items });
      return;
    }

    if (req.method === 'GET' && pathname === '/api/site-settings') {
      const { _raw_map, ...publicState } = state;
      sendJson(res, 200, publicState);
      return;
    }

    if (req.method === 'POST' && pathname === '/api/miniapp/handoff') {
      const body = await readBody(req).catch(() => ({}));
      let p = String((body && body.path) || '/').trim();
      if (!p.startsWith('/') || p.startsWith('//')) p = '/';
      const code = crypto.randomBytes(4).toString('hex');
      try {
        await db.collection('miniapp_handoffs').insertOne({
          _id: code,
          path: p.slice(0, 512),
          created_at: new Date(),
        });
      } catch (_) {}
      sendJson(res, 200, { code });
      return;
    }


    if (req.method === 'POST' && pathname === '/api/filestore/bundle') {
      const body = await readBody(req).catch(() => ({}));
      const slug = String((body && body.slug) || '').trim();
      const scope = ['season', 'extra', 'all'].includes(String((body && body.scope) || '').toLowerCase())
        ? String(body.scope).toLowerCase()
        : 'all';
      const seasonNum = body && body.season != null && Number.isFinite(Number(body.season)) ? Number(body.season) : null;
      const qualityFilter = String((body && body.quality) || '').trim().slice(0, 60);
      const rt = (await db.collection('site_settings').findOne({ _id: 'runtime' })) || {};
      const fsUser = String(rt.filestore_bot_username || '').trim().replace(/^@+/, '');
      if (!fsUser) return sendJson(res, 400, { detail: 'FileStore bot is not configured' });
      if (!slug) return sendJson(res, 400, { detail: 'Missing title slug' });
      const page = await db.collection('catalog_pages').findOne({ slug, published: true }, { projection: { _id: 0, title: 1, groups: 1 } });
      if (!page) return sendJson(res, 404, { detail: 'Title not found' });

      const parseS = (gname) => {
        const t = String(gname || '').replace(/[._]+/g, ' ').trim();
        let m = t.match(/S0*([0-9]{1,3})[ -]*E(?:p|pisode)?[ ]*0*([0-9]{1,4})/i)
          || t.match(/0*([0-9]{1,3})[ ]*[xX][ ]*0*([0-9]{1,4})/)
          || t.match(/Season[ ]*0*([0-9]{1,3})[ -]*(?:Episode|Ep|E)[ ]*0*([0-9]{1,4})/i);
        if (m) return Number(m[1]);
        if (/(?:Episode|Ep)[ ]*0*[0-9]{1,4}/i.test(t)) return 1;
        return null;
      };
      const extractSc = (u) => {
        const s = String(u || '').trim();
        const m1 = s.match(/\/(?:watch|dl|stream|remux)\/([A-Za-z0-9_-]{3,64})/i);
        if (m1) return m1[1];
        const m2 = s.match(/start=file_([A-Za-z0-9_-]{3,64})/i);
        return m2 ? m2[1] : null;
      };

      const codes = [];
      const seen = new Set();
      const bundleGroups = [];
      const rawGroups = Array.isArray(page.groups) ? page.groups : [];
      rawGroups.forEach((g, idx) => {
        if (!g || typeof g !== 'object') return;
        const gName = String(g.name || ('Group ' + (idx + 1))).trim();
        const gs = parseS(gName);
        if (scope === 'season' && seasonNum !== null && gs !== seasonNum) return;
        if (scope === 'extra' && gs !== null) return;
        const gBtns = [];
        for (const b of (Array.isArray(g.buttons) ? g.buttons : [])) {
          if (!b || typeof b !== 'object') continue;
          const sc = extractSc(b.url);
          if (sc) {
            if (!seen.has(sc)) { seen.add(sc); codes.push(sc); }
            gBtns.push({ name: String(b.name || b.text || 'Download').trim() || 'Download', code: sc });
          }
        }
        if (gBtns.length) bundleGroups.push({ name: gName, buttons: gBtns });
      });

      if (!codes.length) return sendJson(res, 404, { detail: 'No FileStore files found for selection' });
      if (bundleGroups.length === 1 && bundleGroups[0].buttons.length === 1) {
        return sendJson(res, 200, { ok: true, url: 'https://t.me/' + fsUser + '?start=file_' + codes[0], count: 1 });
      }
      const tok = crypto.randomBytes(8).toString('hex').slice(0, 10);
      await db.collection('filestore_bundles').updateOne(
        { _id: 'grp:' + tok },
        { $set: { codes, groups: bundleGroups, slug, title: String(page.title || slug), scope, season: seasonNum, quality: qualityFilter || null, created_at: new Date() } },
        { upsert: true }
      );
      return sendJson(res, 200, { ok: true, url: 'https://t.me/' + fsUser + '?start=grp_' + tok, count: codes.length });
    }

    if (req.method === 'GET' && pathname.startsWith('/api/public/title/')) {
      let slug;
      try {
        slug = decodeURIComponent(pathname.slice('/api/public/title/'.length));
      } catch {
        sendJson(res, 400, { error: 'Invalid title slug' });
        return;
      }
      const page = await db.collection('catalog_pages').findOne({ slug, published: true }, { projection: { _id: 0 } });
      if (!page) sendJson(res, 404, { error: 'Title not found' });
      else sendJson(res, 200, serializeCatalogDoc(page, cloudflareUrl));
      return;
    }

    if (pathname.startsWith('/api/admin/')) {
      if (!(await verifyAdminAuth(req, db))) {
        sendUnauthorized(res);
        return;
      }

      if (pathname === '/api/admin/settings' && req.method === 'GET') {
        const { _raw_map, ...publicState } = state;
        sendJson(res, 200, publicState);
        return;
      }

      if (pathname === '/api/admin/settings' && req.method === 'PUT') {
        const body = await readJsonBody(req);
        const runtimeUpdates = {};
        for (const k of ['downloads_enabled', 'streaming_enabled', 'built_in_player_enabled', 'auto_player_redirect']) {
          if (typeof body[k] === 'boolean') runtimeUpdates[k] = body[k];
        }
        if (['all', 'admins', 'owners'].includes(body.access_mode)) {
          runtimeUpdates.access_mode = body.access_mode;
        }
        if (Object.keys(runtimeUpdates).length) {
          await db.collection('site_settings').updateOne({ _id: 'runtime' }, { $set: runtimeUpdates }, { upsert: true });
        }

        const now = new Date();
        let cfTarget = null;
        for (const key of ['base_url', 'backend_url', 'cloudflare_url']) {
          if (typeof body[key] === 'string' && body[key].trim()) {
            const normalized = validPublicUrl(body[key]);
            if (!normalized) {
              sendJson(res, 400, { detail: `${key} must be a valid public HTTP(S) URL` });
              return;
            }
            await db.collection('settings').updateOne(
              { key },
              { $set: { value: normalized, updated_at: now } },
              { upsert: true },
            );
            if (key === 'base_url') {
              cfTarget = normalized;
              if (!isTryCloudflareUrl(normalized)) {
                await db.collection('settings').updateOne(
                  { key: 'website_urls' },
                  { $addToSet: { value: normalized }, $set: { updated_at: now } },
                  { upsert: true },
                );
              }
              await db.collection('settings').updateOne({ key: 'admin_base_url' }, { $set: { value: normalized, updated_at: now } }, { upsert: true });
              await db.collection('settings').updateOne({ key: 'backend_url' }, { $set: { value: normalized, updated_at: now } }, { upsert: true });
              await db.collection('settings').updateOne({ key: 'cloudflare_url' }, { $set: { value: normalized, updated_at: now } }, { upsert: true });
              await db.collection('site_settings').updateOne({ _id: 'runtime' }, { $set: { admin_base_url: normalized, updated_at: now } }, { upsert: true });
            } else {
              cfTarget = normalized;
              await db.collection('settings').updateOne({ key: 'backend_url' }, { $set: { value: normalized, updated_at: now } }, { upsert: true });
              await db.collection('settings').updateOne({ key: 'cloudflare_url' }, { $set: { value: normalized, updated_at: now } }, { upsert: true });
            }
          }
        }

        if (cfTarget) {
          await rewriteAllStoredCatalogButtons(db, cfTarget);
        }

        const updatedState = await getSettingsState(db, req);
        const { _raw_map, ...publicState } = updatedState;
        sendJson(res, 200, publicState);
        return;
      }

      if (pathname === '/api/admin/categories' && req.method === 'GET') {
        const items = await db.collection('catalog_categories').find({}, { projection: { _id: 0 } }).sort({ name: 1 }).toArray();
        sendJson(res, 200, { items });
        return;
      }

      if (pathname === '/api/admin/categories' && req.method === 'POST') {
        const body = await readJsonBody(req);
        const name = String(body.name || '').trim();
        const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
        if (!slug) {
          sendJson(res, 400, { detail: 'Invalid category name' });
          return;
        }
        if (await db.collection('catalog_categories').findOne({ slug })) {
          sendJson(res, 409, { detail: 'Category already exists' });
          return;
        }
        await db.collection('catalog_categories').insertOne({ name, slug, created_at: new Date() });
        sendJson(res, 200, { name, slug });
        return;
      }

      if (pathname.startsWith('/api/admin/categories/') && req.method === 'DELETE') {
        const slug = decodeURIComponent(pathname.slice('/api/admin/categories/'.length));
        if (['movies', 'web-series'].includes(slug)) {
          sendJson(res, 400, { detail: 'Default categories cannot be deleted' });
          return;
        }
        await db.collection('catalog_categories').deleteOne({ slug });
        sendJson(res, 200, { ok: true });
        return;
      }

      
      if (pathname === '/api/tmdb-backdrop' && req.method === 'GET') {
        const id = String(url.searchParams.get('id') || '').trim();
        const titleParam = String(url.searchParams.get('title') || '').trim();
        const slugParam = String(url.searchParams.get('slug') || '').trim();
        const mediaType = String(url.searchParams.get('type') || 'movie').toLowerCase() === 'tv' ? 'tv' : 'movie';
        if ((!id || !/^\d+$/.test(id)) && !titleParam) return json(res, 400, { error: 'id or title required' });
        const tmdbKey = String(process.env.TMDB_API_KEY || state._raw_map?.tmdb_api_key || '').trim();
        if (!tmdbKey) return json(res, 503, { error: 'TMDB not configured' });
        try {
          if (slugParam) {
            const bySlug = await db.collection('catalog_pages').findOne({ slug: slugParam }, { projection: { backdrop_path: 1, poster_path: 1, tmdb_id: 1, backdrop_lang_en_v2: 1 } });
            if (bySlug && bySlug.backdrop_path && bySlug.backdrop_lang_en_v2) {
              return json(res, 200, { backdrop_path: bySlug.backdrop_path, poster_path: bySlug.poster_path || '', tmdb_id: bySlug.tmdb_id || null });
            }
          }
          if (id && /^\d+$/.test(id)) {
            const idNum = Number(id);
            const idQuery = { $or: [{ tmdb_id: idNum }, { tmdb_id: String(idNum) }, { tmdb_id: id }] };
            const page = await db.collection('catalog_pages').findOne(idQuery, { projection: { backdrop_path: 1, poster_path: 1, backdrop_lang_en_v2: 1 } });
            if (page && page.backdrop_path && page.backdrop_lang_en_v2) {
              return json(res, 200, { backdrop_path: page.backdrop_path, poster_path: page.poster_path || '', tmdb_id: idNum });
            }
          }
          let data = null;
          let resolvedId = (id && /^\d+$/.test(id)) ? Number(id) : null;
          if (resolvedId) {
            let r = await fetch(
              'https://api.themoviedb.org/3/' + mediaType + '/' + resolvedId + '?api_key=' + encodeURIComponent(tmdbKey) + '&language=en-US',
              { signal: AbortSignal.timeout(10000) }
            );
            if (!r.ok) {
              const other = mediaType === 'tv' ? 'movie' : 'tv';
              r = await fetch(
                'https://api.themoviedb.org/3/' + other + '/' + resolvedId + '?api_key=' + encodeURIComponent(tmdbKey) + '&language=en-US',
                { signal: AbortSignal.timeout(10000) }
              );
            }
            if (r.ok) data = await r.json();
          } else if (titleParam) {
            const hit = await searchExactTmdbByTitle(tmdbKey, titleParam, mediaType, '', 10000);
            if (hit) { data = hit; resolvedId = hit.id || null; }
          }
          if (!data) return json(res, 200, { backdrop_path: '', poster_path: '', tmdb_id: null });
          let backdrop = data.backdrop_path || '';
          let poster = data.poster_path || '';
          try {
            const imgRes = await fetch('https://api.themoviedb.org/3/' + (data.media_type === 'tv' || mediaType === 'tv' ? 'tv' : 'movie') + '/' + (resolvedId || id) + '/images?api_key=' + encodeURIComponent(tmdbKey) + '&include_image_language=en,null', { signal: AbortSignal.timeout(5000) });
            if (imgRes.ok) {
              const imgJson = await imgRes.json();
              backdrop = pickTmdbEnImage(imgJson.backdrops, backdrop);
              poster = pickTmdbEnImage(imgJson.posters, poster);
            }
          } catch (_) {}
          if (backdrop || poster || resolvedId) {
            const patch = { backdrop_lang_en: true, backdrop_lang_en_v2: true, updated_at: new Date() };
            if (backdrop) patch.backdrop_path = backdrop;
            if (poster) patch.poster_path = poster;
            if (resolvedId) patch.tmdb_id = resolvedId;
            if (slugParam) {
              await db.collection('catalog_pages').updateOne({ slug: slugParam }, { $set: patch }).catch(() => {});
            } else if (resolvedId) {
              await db.collection('catalog_pages').updateMany({ $or: [{ tmdb_id: resolvedId }, { tmdb_id: String(resolvedId) }] }, { $set: patch }).catch(() => {});
            }
          }
          return json(res, 200, { backdrop_path: backdrop, poster_path: poster, tmdb_id: resolvedId });
        } catch (e) {
          return json(res, 502, { error: 'TMDB error' });
        }
      }

      if (pathname === '/api/admin/tmdb-search' && req.method === 'GET') {
        const q = (searchParams.get('q') || '').trim();
        const mediaType = searchParams.get('media_type') || 'multi';
        const tmdbKey = String(process.env.TMDB_API_KEY || state._raw_map?.tmdb_api_key || '').trim();
        if (!tmdbKey) {
          sendJson(res, 503, { detail: 'TMDB_API_KEY is not configured' });
          return;
        }
        const tmdbUrl = new URL(`https://api.themoviedb.org/3/search/${encodeURIComponent(mediaType)}`);
        tmdbUrl.searchParams.set('api_key', tmdbKey);
        tmdbUrl.searchParams.set('query', q);
        tmdbUrl.searchParams.set('include_adult', 'false');
        tmdbUrl.searchParams.set('language', 'en-US');
        const r = await fetch(tmdbUrl.toString());
        if (!r.ok) {
          sendJson(res, 502, { detail: `TMDB search failed with HTTP ${r.status}` });
          return;
        }
        const payload = await r.json();
        const items = (payload.results || []).slice(0, 20).map((x) => ({
          id: x.id,
          media_type: x.media_type || (mediaType !== 'multi' ? mediaType : 'movie'),
          title: x.title || x.name,
          overview: x.overview || '',
          poster_path: x.poster_path || '',
          backdrop_path: x.backdrop_path || '',
          release_date: x.release_date || x.first_air_date || '',
          rating: x.vote_average,
        }));
        sendJson(res, 200, { items });
        return;
      }

      if (pathname === '/api/admin/pages' && req.method === 'GET') {
        const q = (searchParams.get('q') || '').trim().slice(0, 100);
        const query = q
          ? {
              $or: [
                { title: { $regex: q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), $options: 'i' } },
                { slug: { $regex: q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), $options: 'i' } },
              ],
            }
          : {};
        const rows = await db.collection('catalog_pages').find(query, { projection: { _id: 0, overview: 0, groups: 0 } }).sort({ updated_at: -1, created_at: -1 }).limit(300).toArray();
        sendJson(res, 200, { items: rows.map((r) => serializeCatalogDoc(r, cloudflareUrl)) });
        return;
      }

      if (pathname === '/api/admin/pages' && req.method === 'POST') {
        const body = await readJsonBody(req);
        const title = String(body.title || '').trim();
        if (!title) {
          sendJson(res, 400, { detail: 'Title is required' });
          return;
        }
        let slug = title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || crypto.randomBytes(5).toString('hex');
        const base = slug;
        let i = 2;
        while (await db.collection('catalog_pages').findOne({ slug })) {
          slug = `${base}-${i++}`;
        }
        const categoryIds = Array.isArray(body.category_ids) ? body.category_ids.map(String).filter(Boolean) : [];
        const groups = normalizeAndRewritePageGroups(Array.isArray(body.groups) ? body.groups : [], cloudflareUrl);
        const now = new Date();
        const doc = {
          slug,
          title,
          overview: String(body.overview || ''),
          poster_path: String(body.poster_path || ''),
          backdrop_path: String(body.backdrop_path || ''),
          release_date: String(body.release_date || ''),
          rating: body.rating !== null && body.rating !== undefined && body.rating !== '' ? Number(body.rating) : null,
          media_type: body.media_type === 'tv' ? 'tv' : 'movie',
          category_ids: categoryIds,
          category_slugs: categoryIds.length ? categoryIds : [body.media_type === 'tv' ? 'web-series' : 'movies'],
          groups,
          tmdb_id: body.tmdb_id || null,
          imdb_id: String(body.imdb_id || ''),
          genres: Array.isArray(body.genres) ? body.genres : [],
          runtime: body.runtime || null,
          backdrop_lang_en: true,
          backdrop_lang_en_v2: true,
          published: true,
          created_at: now,
          updated_at: now,
        };
        if (body.tmdb_id) {
          const tmdbKeyPost = String(process.env.TMDB_API_KEY || state._raw_map?.tmdb_api_key || '').trim();
          if (tmdbKeyPost) {
            try {
              const ep = body.media_type === 'tv' ? 'tv' : 'movie';
              const dr = await fetch(`https://api.themoviedb.org/3/${ep}/${encodeURIComponent(body.tmdb_id)}?api_key=${encodeURIComponent(tmdbKeyPost)}&append_to_response=images&language=en-US&include_image_language=en,null`, { signal: AbortSignal.timeout(6000) });
              if (dr.ok) {
                const mj = await dr.json();
                const imgs = mj.images || {};
                const enBd = pickTmdbEnImage(imgs.backdrops, mj.backdrop_path || '');
                const enPs = pickTmdbEnImage(imgs.posters, mj.poster_path || '');
                if (enBd && (!doc.backdrop_path || doc.backdrop_path.startsWith('/'))) doc.backdrop_path = enBd;
                if (enPs && (!doc.poster_path || doc.poster_path.startsWith('/'))) doc.poster_path = enPs;
              }
            } catch (_) {}
          }
        }
        await db.collection('catalog_pages').insertOne(doc);
        const webBase = state.vercel_url || '';
        sendJson(res, 200, { slug, url: `${webBase}/title/${slug}` });
        return;
      }

      if (pathname.startsWith('/api/admin/pages/')) {
        const slug = decodeURIComponent(pathname.slice('/api/admin/pages/'.length));
        if (req.method === 'GET') {
          const page = await db.collection('catalog_pages').findOne({ slug }, { projection: { _id: 0 } });
          if (!page) sendJson(res, 404, { detail: 'Page not found' });
          else sendJson(res, 200, serializeCatalogDoc(page, cloudflareUrl));
          return;
        }
        if (req.method === 'PUT') {
          const body = await readJsonBody(req);
          const categoryIds = Array.isArray(body.category_ids) ? body.category_ids.map(String).filter(Boolean) : [];
          const groups = normalizeAndRewritePageGroups(Array.isArray(body.groups) ? body.groups : [], cloudflareUrl);
          const updateDoc = {
            title: String(body.title || '').trim(),
            overview: String(body.overview || ''),
            poster_path: String(body.poster_path || ''),
            backdrop_path: String(body.backdrop_path || ''),
            release_date: String(body.release_date || ''),
            rating: body.rating !== null && body.rating !== undefined && body.rating !== '' ? Number(body.rating) : null,
            media_type: body.media_type === 'tv' ? 'tv' : 'movie',
            category_ids: categoryIds,
            category_slugs: categoryIds,
            groups,
            backdrop_lang_en: true,
            backdrop_lang_en_v2: true,
            updated_at: new Date(),
          };
          const result = await db.collection('catalog_pages').updateOne({ slug }, { $set: updateDoc });
          if (!result.matchedCount) sendJson(res, 404, { detail: 'Page not found' });
          else {
            if (cloudflareUrl && /^https?:\/\//i.test(cloudflareUrl)) {
              fetch(`${cloudflareUrl.replace(/\/+$/, '')}/api/admin/autoupdate/trigger`, {
                method: 'POST',
                headers: {
                  'Content-Type': 'application/json',
                  ...(req.headers.authorization ? { Authorization: req.headers.authorization } : {}),
                },
                body: JSON.stringify({ slug }),
              }).catch(() => {});
            }
            sendJson(res, 200, { ok: true, groups });
          }
          return;
        }
        if (req.method === 'DELETE') {
          const result = await db.collection('catalog_pages').deleteOne({ slug });
          if (!result.deletedCount) sendJson(res, 404, { detail: 'Page not found' });
          else sendJson(res, 200, { ok: true, deleted: slug });
          return;
        }
      }
    }

    if (req.method === 'GET' && pathname === '/') {
      const [rawItems, rawCats] = await Promise.all([
        db.collection('catalog_pages').find({ published: true }, { projection: { _id: 0, overview: 0, groups: 0 } }).sort({ updated_at: -1, created_at: -1 }).limit(1000).toArray(),
        db.collection('catalog_categories').find({}, { projection: { _id: 0 } }).sort({ name: 1 }).toArray(),
      ]);
      const initialItems = rawItems.map((item) => { const s = serializeCatalogDoc(item, cloudflareUrl); delete s.groups; return s; });
      const initialCategories = rawCats.length
        ? rawCats.map((c) => ({ name: c.name, slug: c.slug }))
        : [
            { name: 'Movies', slug: 'movies' },
            { name: 'Series', slug: 'series' },
          ];
      sendHtml(res, 200, renderIndexHtml(initialItems, initialCategories, searchParams.get('q') || ''), 'public, s-maxage=30, stale-while-revalidate=180');
      return;
    }

    if (req.method === 'GET' && pathname === '/search') {
      const q = (searchParams.get('q') || '').trim().slice(0, 100);
      const rawType = (searchParams.get('type') || '').trim();
      const typeFilter = ['movie', 'tv'].includes(rawType) ? rawType : '';
      const yearFilter = (searchParams.get('year') || '').trim().slice(0, 4);
      const genreFilter = (searchParams.get('genre') || '').trim().slice(0, 40);
      const categoryFilter = (searchParams.get('category') || '').trim().slice(0, 40);

      const query = { published: true };
      if (typeFilter === 'tv') query.media_type = { $in: ['tv', 'series', 'web-series'] };
      else if (typeFilter === 'movie') query.media_type = 'movie';
      if (categoryFilter) query.category_slugs = categoryFilter;
      if (/^\d{4}$/.test(yearFilter)) query.release_date = { $regex: `^${yearFilter}` };
      if (genreFilter) query.genres = { $regex: genreFilter.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), $options: 'i' };
      if (q) {
        const safe = q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        query.$or = [
          { title: { $regex: safe, $options: 'i' } },
          { overview: { $regex: safe, $options: 'i' } },
          { genres: { $regex: safe, $options: 'i' } },
        ];
      }

      const [rawRows, cats, genreDocs] = await Promise.all([
        db.collection('catalog_pages').find(query, { projection: { _id: 0, overview: 0, groups: 0 } }).sort({ updated_at: -1, created_at: -1 }).limit(1000).toArray(),
        db.collection('catalog_categories').find({}, { projection: { _id: 0 } }).sort({ name: 1 }).toArray(),
        db.collection('catalog_pages').find({ published: true, genres: { $exists: true } }, { projection: { genres: 1 } }).toArray(),
      ]);
      const allGenres = new Set();
      for (const d of genreDocs) {
        for (const g of d.genres || []) {
          if (typeof g === 'string' && g.trim()) allGenres.add(g.trim());
        }
      }
      sendHtml(
        res,
        200,
        renderSearchHtml({
          results: rawRows.map((r) => serializeCatalogDoc(r, cloudflareUrl)),
          query: q,
          typeFilter,
          yearFilter,
          genreFilter,
          categoryFilter,
          categories: cats,
          genres: [...allGenres].sort(),
        }),
      );
      return;
    }

    if (req.method === 'GET' && pathname.startsWith('/title/')) {
      // Final gate: never serve title HTML when shortener is enabled without a valid key
      {
        const cfg = await loadShortenerConfig(db);
        if (isShortenerEnabled(cfg)) {
          const target = pathname + (search || '');
          const token = parseCookies(req).site_access || '';
          const now = Math.floor(Date.now() / 1000);
          let authorized = false;
          if (token) {
            authorized = Boolean(await db.collection('access_keys').findOne({ token, expires_at: { $gt: now } }));
            if (!authorized) {
              try {
                const client = await getMongoClient();
                for (const name of dbCandidateNames()) {
                  if (resolvedDbName && name === resolvedDbName) continue;
                  const rec = await client.db(name).collection('access_keys').findOne({ token, expires_at: { $gt: now } });
                  if (rec) { authorized = true; break; }
                }
              } catch {}
            }
          }
          if (!authorized) {
            sendKeyPage(res, target);
            return;
          }
        }
      }
      let slug = decodeURIComponent(pathname.slice('/title/'.length));
      if (slug.endsWith('/')) slug = slug.slice(0, -1);
      let rawPage = await db.collection('catalog_pages').findOne({ slug, published: true }, { projection: { _id: 0 } });
      if (!rawPage) {
        // case-insensitive / alternate DB fallback for the page itself
        rawPage = await db.collection('catalog_pages').findOne(
          { slug: { $regex: `^${slug.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}$`, $options: 'i' }, published: true },
          { projection: { _id: 0 } },
        );
      }
      if (!rawPage) {
        try {
          const client = await getMongoClient();
          for (const name of dbCandidateNames()) {
            if (resolvedDbName && name === resolvedDbName) continue;
            rawPage = await client.db(name).collection('catalog_pages').findOne({ slug, published: true }, { projection: { _id: 0 } });
            if (rawPage) break;
          }
        } catch {}
      }
      if (!rawPage) {
        sendHtml(
          res,
          404,
          renderBaseLayout({
            title: 'Title Not Found · HITLER YT',
            content: '<p class="muted" style="padding:48px 0;text-align:center">Title not found. <a href="/" style="color:var(--yellow)">Back to Home</a></p>',
          }),
        );
        return;
      }
      const page = serializeCatalogDoc(rawPage, cloudflareUrl);
      const settingsState = await getSettingsState(db, req);
      const fsUser = (settingsState.filestore_bot_username || '').trim().replace(/^@+/, '');
      sendHtml(res, 200, renderTitleHtml(page, cloudflareUrl, fsUser));
      return;
    }

    if (req.method === 'GET' && (pathname === '/panel' || pathname === '/admin/panel')) {
      if (!(await verifyAdminAuth(req, db))) {
        sendUnauthorized(res);
        return;
      }
      sendHtml(res, 200, renderPanelHtml(state));
      return;
    }

    const requestPath = pathname + search;

    // Same-origin media proxy (do NOT 307 to ngrok — browser hits interstitial HTML and custom-player fails).
    // URL structure stays /stream|/dl|/remux|/api/tracks — body is proxied from backend with skip header.
    if (
      pathname.startsWith('/stream/') ||
      pathname.startsWith('/dl/') ||
      pathname.startsWith('/remux/') ||
      pathname.startsWith('/audio-aac/') ||
      pathname.startsWith('/subtitle/') ||
      pathname.startsWith('/range/') ||
      pathname.startsWith('/api/sub/') ||
      pathname.startsWith('/api/main-stream/') ||
      pathname.startsWith('/api/stream-token/') ||
      pathname.startsWith('/api/tracks/') ||
      pathname.startsWith('/api/prewarm/') ||
      pathname === '/tv' ||
      pathname.startsWith('/tv/')
    ) {
      if (req.method === 'OPTIONS') {
        res.statusCode = 204;
        res.setHeader('Access-Control-Allow-Origin', '*');
        res.setHeader('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS');
        res.setHeader('Access-Control-Allow-Headers', 'Range, Content-Type, Accept, Origin, ngrok-skip-browser-warning');
        res.setHeader('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges, Content-Disposition, Content-Type');
        res.setHeader('Access-Control-Max-Age', '86400');
        res.end();
        return;
      }
      if (!cloudflareUrl || isVercelUrl(cloudflareUrl)) {
        sendJson(res, 503, {
          error: 'ngrok tunnel URL is not configured yet',
          message: 'Wait a few seconds for the VPS ngrok tunnel to auto-sync to MongoDB, or set it via /baseurl.',
        });
        return;
      }
      const rawProxyPool = [cloudflareUrl]
        .concat(Array.isArray(state.proxy_urls) ? state.proxy_urls : [])
        .concat(Array.isArray(state.backup_urls) ? state.backup_urls : [])
        .concat(String(process.env.MEDIA_PROXY_URLS || '').split(',').map((s) => s.trim()))
        .filter((u, i, arr) => u && /^https?:\/\//i.test(u) && !isVercelUrl(u) && arr.indexOf(u) === i);
      const proxyPool = _sortProxyPoolByHealth(rawProxyPool);

      // Direct fastest-server bypass for /dl/ when backend is a direct VPS/CDN (non-ngrok)
      if (pathname.startsWith('/dl/') && req.headers['x-force-proxy'] !== '1') {
        const fastestDirect = proxyPool.find((u) => !/ngrok/i.test(u));
        if (fastestDirect) {
          const directTarget = fastestDirect.replace(/\/+$/, '') + requestPath;
          res.statusCode = 307;
          res.setHeader('Location', directTarget);
          res.setHeader('Cache-Control', 'no-store');
          res.setHeader('Access-Control-Allow-Origin', '*');
          res.end();
          return;
        }
      }

      let activeClientReq = null;
      let clientClosed = false;
      req.on('close', () => {
        clientClosed = true;
        try { if (activeClientReq && !res.writableEnded) activeClientReq.destroy(); } catch (_) {}
      });

      const tryProxyAt = (poolIdx) => {
        if (clientClosed || res.headersSent) return;
        const base = (proxyPool[poolIdx] || cloudflareUrl).replace(/\/+$/, '');
        const targetUrl = new URL(`${base}${requestPath}`);
        const transport = targetUrl.protocol === 'https:' ? https : http;
        const proxyAgent = targetUrl.protocol === 'https:' ? _proxyHttpsAgent : _proxyHttpAgent;
        const headers = {
          accept: req.headers.accept || '*/*',
          'user-agent': req.headers['user-agent'] || 'Stream-Vercel-Gateway',
          host: targetUrl.host,
          'x-forwarded-host': req.headers.host || '',
          'x-forwarded-proto': 'https',
          'ngrok-skip-browser-warning': '1',
        };
        if (pathname.startsWith('/stream/') && req.method === 'GET') {
          const rawR = String(req.headers.range || '').trim();
          const mR = rawR.match(/^bytes=(\d+)-(\d*)$/i);
          if (mR) {
            const rStart = parseInt(mR[1], 10);
            const rEnd = mR[2] ? parseInt(mR[2], 10) : -1;
            const maxEnd = rStart + (2 * 1024 * 1024) - 1;
            headers.range = 'bytes=' + rStart + '-' + ((rEnd >= rStart && rEnd <= maxEnd) ? rEnd : maxEnd);
          } else if (!rawR) {
            headers.range = 'bytes=0-' + ((2 * 1024 * 1024) - 1);
          } else {
            headers.range = rawR;
          }
        } else if (req.headers.range) {
          headers.range = req.headers.range;
        }
        if (req.headers['if-range']) headers['if-range'] = req.headers['if-range'];
        if (req.headers['content-type']) headers['content-type'] = req.headers['content-type'];

        const _reqStartedAt = Date.now();
        const _fwdMethod = (req.method === 'HEAD' || req.method === 'POST') ? req.method : 'GET';
        let _postBuf = null;
        if (_fwdMethod === 'POST') {
          if (req.body !== undefined && req.body !== null) {
            _postBuf = Buffer.isBuffer(req.body) ? req.body : Buffer.from(typeof req.body === 'string' ? req.body : JSON.stringify(req.body));
            headers['content-length'] = String(_postBuf.length);
            if (!headers['content-type']) headers['content-type'] = 'application/json';
          }
        }
        const clientReq = transport.request(
          targetUrl,
          { method: _fwdMethod, headers, agent: proxyAgent },
          (backendRes) => {
            const responseHeaders = { ...backendRes.headers };
            const status = backendRes.statusCode || 502;
            const ctype = String(responseHeaders['content-type'] || responseHeaders['Content-Type'] || '').toLowerCase();
            const ngrokErr = responseHeaders['ngrok-error-code'] || responseHeaders['Ngrok-Error-Code'] || '';
            if (ngrokErr || status === 403 || status === 429 || status === 502 || status === 503 || (ctype.includes('text/html') && status >= 400)) {
              _recordProxyHealth(base, Date.now() - _reqStartedAt, true);
              backendRes.resume();
              if (poolIdx + 1 < proxyPool.length) {
                tryProxyAt(poolIdx + 1);
                return;
              }
              const msg = ngrokErr === 'ERR_NGROK_725'
                ? 'VPS tunnel bandwidth limit reached (ngrok). Upgrade ngrok plan or wait for monthly reset, then streams will work again.'
                : (ngrokErr
                  ? ('Media tunnel error: ' + ngrokErr + '. Check VPS ngrok is online and not rate-limited.')
                  : 'Media backend returned an error page instead of video. Check VPS/ngrok tunnel.');
              sendJson(res, status === 403 || status === 429 ? status : 502, {
                error: 'Media backend unavailable',
                message: msg,
                ngrok_error: ngrokErr || null,
              });
              return;
            }
            responseHeaders['access-control-allow-origin'] = '*';
            responseHeaders['access-control-expose-headers'] = 'Content-Length, Content-Range, Accept-Ranges, Content-Disposition, Content-Type';
            responseHeaders['access-control-allow-methods'] = 'GET, HEAD, OPTIONS';
            if (pathname.startsWith('/range/')) {
              responseHeaders['cache-control'] = 'public, max-age=2592000, s-maxage=2592000, immutable';
            } else if (pathname.startsWith('/api/sub/') || pathname.startsWith('/api/tracks/') || pathname.startsWith('/subtitle/')) {
              responseHeaders['cache-control'] = 'public, max-age=3600, s-maxage=3600';
            } else if (pathname.startsWith('/dl/') && (status === 200 || status === 206)) {
              responseHeaders['vary'] = 'Range';
              responseHeaders['cache-control'] = 'public, max-age=3600, no-transform';
            } else if (pathname.startsWith('/stream/') && status === 206) {
              responseHeaders['vary'] = 'Range';
              responseHeaders['cache-control'] = 'public, max-age=300, no-transform';
            } else {
              responseHeaders['cache-control'] = 'no-store, no-cache, must-revalidate, max-age=0';
            }
            delete responseHeaders['content-encoding'];
            delete responseHeaders['transfer-encoding'];
            delete responseHeaders['location'];
            _recordProxyHealth(base, Date.now() - _reqStartedAt, false);
            res.writeHead(status, responseHeaders);
            if (req.method === 'HEAD') {
              res.end();
              backendRes.resume();
              return;
            }
            try { clientReq.setTimeout(0); if (res.socket) res.socket.setNoDelay(true); } catch (_) {}
            backendRes.pipe(res);
          }
        );
        activeClientReq = clientReq;
        clientReq.on('error', (error) => {
          _recordProxyHealth(base, Date.now() - _reqStartedAt, true);
          if (clientClosed) return;
          if (!res.headersSent && poolIdx + 1 < proxyPool.length) {
            tryProxyAt(poolIdx + 1);
            return;
          }
          if (!res.headersSent) {
            sendJson(res, 502, {
              error: 'Bad Gateway',
              message: 'Could not connect to media backend.',
              detail: String(error?.message || error),
            });
          } else {
            res.destroy(error);
          }
        });
        clientReq.setTimeout(45000, () => { try { clientReq.destroy(new Error('Upstream timeout')); } catch (_) {} });
        if (_postBuf && _postBuf.length > 0) clientReq.write(_postBuf);
        clientReq.end();
      };
      tryProxyAt(0);
      return;
    }

    if ((req.method === 'GET' || req.method === 'HEAD') && (pathname === '/watch' || pathname.startsWith('/watch/'))) {
      if (pathname === '/watch') {
        const qp = String(searchParams.get('path') || searchParams.get('code') || '').trim();
        const qu = String(searchParams.get('url') || '').trim();
        if (qp) {
          const m = qp.match(/(?:^|\/)?(?:watch|dl|stream|remux)\/([A-Za-z0-9_-]{3,64})(?:\/|$|\?|#)/i);
          pathname = '/watch/' + (m ? m[1] : qp.replace(/^\/+/, '').split('/')[0]);
        } else if (qu) {
          const m = qu.match(/(?:^|\/)?(?:watch|dl|stream|remux)\/([A-Za-z0-9_-]{3,64})(?:\/|$|\?|#)/i) || qu.match(/[?&]start=file_([A-Za-z0-9_-]{3,64})(?:&|$|#)/i);
          pathname = '/watch/' + (m ? m[1] : 'ext');
        }
      }
      // Pathname from getRequestPath has no query; short code only.
      // Button URLs from the bot are already full /watch/<code> links — we only need the code.
      let shortCodeRaw = pathname.slice('/watch/'.length);
      if (shortCodeRaw.includes('/')) shortCodeRaw = shortCodeRaw.split('/')[0];
      // Strip accidental query fragments if any proxy left them on path
      shortCodeRaw = shortCodeRaw.split('?')[0].split('#')[0];
      let shortCode = '';
      try { shortCode = decodeURIComponent(shortCodeRaw); } catch { shortCode = shortCodeRaw; }
      shortCode = String(shortCode || '').trim();
      if (!shortCode) {
        sendJson(res, 404, { detail: 'Link not found' });
        return;
      }
      let mixDoc = null;
      let fileData = null;
      if (shortCode.startsWith('mix_')) {
        mixDoc = await db.collection('mixbatches').findOne({ _id: shortCode });
        const mixItems = (mixDoc && Array.isArray(mixDoc.items)) ? mixDoc.items : [];
        if (!mixDoc || !mixItems.length) {
          sendJson(res, 404, { detail: 'MixBatch not found' });
          return;
        }
        const rawG = parseInt(searchParams.get('g') || '0', 10);
        const gIdx = Number.isFinite(rawG) ? Math.max(0, Math.min(rawG, mixItems.length - 1)) : 0;
        const activeCode = String((mixItems[gIdx] && mixItems[gIdx].short_code) || '');
        fileData = activeCode ? await db.collection('files').findOne({ short_code: activeCode }) : null;
      } else {
        fileData = await db.collection('files').findOne({ short_code: shortCode });
      }
      if (!fileData) {
        sendJson(res, 404, { detail: 'Link not found' });
        return;
      }
      if (fileData.external_url) {
        try {
          let pr = await fetch(fileData.external_url, { method: 'HEAD', redirect: 'follow', signal: AbortSignal.timeout(6000) });
          if (pr.status === 403 || pr.status === 405 || pr.status === 501) {
            pr = await fetch(fileData.external_url, { method: 'GET', headers: { Range: 'bytes=0-0' }, redirect: 'follow', signal: AbortSignal.timeout(6000) });
          }
          if (!pr.ok) {
            sendHtml(res, 410, renderBaseLayout({
              title: 'Watch Link Dead',
              content: '<div class="page-hero"><h1>Watch Link Dead</h1><p>The source download link for this file is offline or removed (HTTP ' + pr.status + ').</p></div>',
            }));
            return;
          }
        } catch (_) {
          sendHtml(res, 410, renderBaseLayout({
            title: 'Watch Link Dead',
            content: '<div class="page-hero"><h1>Watch Link Dead</h1><p>The source download link for this file is unreachable.</p></div>',
          }));
          return;
        }
      }

      // Title context for prev/next, switch, related groups (works on Vercel website)
      // Use searchParams from getRequestPath — NOT a missing `url` variable.
      let titleSlug = String(searchParams.get('title') || '').trim();
      let groupIndex = parseInt(searchParams.get('g') || '0', 10);
      let buttonIndex = parseInt(searchParams.get('b') || '0', 10);
      if (!Number.isFinite(groupIndex) || groupIndex < 0) groupIndex = 0;
      if (!Number.isFinite(buttonIndex) || buttonIndex < 0) buttonIndex = 0;

      let watchGroups = [];
      let posterUrl = '';
      // Resolve title page: explicit ?title=slug, else find by short_code in watch button URLs
      let resolvedPage = null;
      try {
        if (titleSlug) {
          resolvedPage = await db.collection('catalog_pages').findOne({ slug: titleSlug, published: true });
        }
        if (!resolvedPage && shortCode) {
          // Match any catalog page whose watch button URL contains this short code
          const codeRe = shortCode.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
          resolvedPage = await db.collection('catalog_pages').findOne({
            published: true,
            'groups.buttons.url': { $regex: codeRe, $options: 'i' },
          });
          if (!resolvedPage) {
            // Broader scan (limited) for rewritten / absolute URLs
            const candidates = await db.collection('catalog_pages').find(
              { published: true, 'groups.0': { $exists: true } },
              { projection: { slug: 1, groups: 1, poster_path: 1, title: 1 } }
            ).limit(1000).toArray();
            for (const cand of candidates) {
              const groups = Array.isArray(cand.groups) ? cand.groups : [];
              const hit = groups.some((g) => (g.buttons || []).some((b) => String((b && b.url) || '').includes(shortCode)));
              if (hit) { resolvedPage = cand; break; }
            }
          }
        }
        if (resolvedPage) {
          const page = serializeCatalogDoc(resolvedPage, cloudflareUrl || '');
          if (!titleSlug && page.slug) titleSlug = String(page.slug);
          posterUrl = pagePosterPath(page.poster_path || '');
          const allGroups = Array.isArray(page.groups) ? page.groups : [];
          const mixCodesNeeded = [];
          for (const g of allGroups) {
            const box = String((g && g.box) || 'watch').trim().toLowerCase();
            if (box && box !== 'watch') continue;
            for (const btn of (g && g.buttons) || []) {
              if (!btn || typeof btn !== 'object') continue;
              const u = String(btn.url || btn.link || '').trim();
              const mm = u.match(/\/watch\/(mix_[A-Za-z0-9_-]+)/);
              if (mm && !mixCodesNeeded.includes(mm[1])) mixCodesNeeded.push(mm[1]);
            }
          }
          const mixCacheMap = {};
          if (mixCodesNeeded.length) {
            const mdocs = await db.collection('mixbatches').find({ _id: { $in: mixCodesNeeded } }).toArray();
            for (const md of mdocs) mixCacheMap[String(md._id)] = md;
          }
          const mergedToAppend = [];
          let mergedPartNum = 0;
          for (const g of allGroups) {
            const box = String((g && g.box) || 'watch').trim().toLowerCase();
            // Treat missing/empty box as watch (same as title page)
            if (box && box !== 'watch') continue;
            const buttons = [];
            for (const btn of (g && g.buttons) || []) {
              if (!btn || typeof btn !== 'object') continue;
              const u = String(btn.url || btn.link || '').trim();
              const name = String(btn.name || btn.text || 'Watch').trim() || 'Watch';
              const mm = u.match(/\/watch\/(mix_[A-Za-z0-9_-]+)/);
              if (mm && mixCacheMap[mm[1]]) {
                const md = mixCacheMap[mm[1]];
                const itemsArr = Array.isArray(md.items) ? md.items : [];
                itemsArr.forEach((it, idxM) => {
                  mergedPartNum += 1;
                  const pName = String((it && it.name) || ('Part ' + (idxM + 1))).trim();
                  const scM = String((it && it.short_code) || '').trim();
                  if (scM) {
                    mergedToAppend.push({
                      name: pName,
                      tag: String(mergedPartNum),
                      merged: true,
                      mix_code: mm[1],
                      buttons: [{ name: pName, url: '/watch/' + scM }],
                    });
                  }
                });
              } else if (u) {
                buttons.push({ name, url: u });
              }
            }
            if (buttons.length) {
              watchGroups.push({
                name: String((g && g.name) || 'Watch Group').trim() || 'Watch Group',
                buttons,
              });
            }
          }
          if (mergedToAppend.length) {
            if (shortCode.startsWith('mix_')) {
              const matchIdx = Math.max(0, mergedToAppend.findIndex(mg => mg.mix_code === shortCode));
              groupIndex = watchGroups.length + matchIdx + (groupIndex < mergedToAppend.length ? groupIndex : 0);
              buttonIndex = 0;
            }
            watchGroups.push(...mergedToAppend);
          }
          if (groupIndex >= watchGroups.length) groupIndex = 0;
          if (watchGroups[groupIndex] && buttonIndex >= (watchGroups[groupIndex].buttons || []).length) {
            buttonIndex = 0;
          }
        }
      } catch (e) {
        console.warn('watch title context failed', e);
      }
      if (!watchGroups.length && mixDoc && Array.isArray(mixDoc.items)) {
        const mixItems = mixDoc.items;
        if (groupIndex >= mixItems.length) groupIndex = 0;
        buttonIndex = 0;
        mixItems.forEach((it, idxM) => {
          const nm = String((it && it.name) || ('Part ' + (idxM + 1))).trim();
          const scM = String((it && it.short_code) || '').trim();
          if (scM) {
            watchGroups.push({
              name: nm,
              tag: String(idxM + 1),
              merged: true,
              mix_code: shortCode,
              buttons: [{ name: nm, url: '/watch/' + scM }],
            });
          }
        });
      }

      const fsUser = String(state.filestore_bot_username || '').replace(/^@+/, '');
      // Render watch HTML on Vercel; stream/dl still use cloudflare/backend origin in the page.
      sendHtml(
        res,
        200,
        renderWatchHtml(fileData, state, cloudflareUrl, {
          titleSlug,
          groupIndex,
          buttonIndex,
          watchGroups,
          posterUrl,
          titlePage: resolvedPage || null,
          filestoreUsername: fsUser,
        }),
        'public, s-maxage=30, stale-while-revalidate=180',
      );
      return;
    }

    // Media proxy: same-origin /stream|/dl|/remux for custom-player multi-audio (DDStream pattern)
    const isMediaProxy = /^\/(stream|dl|remux)\//.test(pathname);
    if (req.method === 'OPTIONS' && isMediaProxy) {
      res.statusCode = 204;
      res.setHeader('Access-Control-Allow-Origin', '*');
      res.setHeader('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS');
      res.setHeader('Access-Control-Allow-Headers', 'Range, Content-Type, Accept, Origin, ngrok-skip-browser-warning');
      res.setHeader('Access-Control-Expose-Headers', 'Content-Length, Content-Range, Accept-Ranges, Content-Disposition, Content-Type');
      res.setHeader('Access-Control-Max-Age', '86400');
      res.end();
      return;
    }

    if (!cloudflareUrl || isVercelUrl(cloudflareUrl)) {
      sendJson(res, 404, { error: 'Not found', path: pathname });
      return;
    }

    const targetUrl = new URL(`${cloudflareUrl}${requestPath}`);
    const transport = targetUrl.protocol === 'https:' ? https : http;
    const headers = {
      accept: req.headers.accept || '*/*',
      'user-agent': req.headers['user-agent'] || 'HITLER YT-Vercel-Gateway',
      host: targetUrl.host,
      'x-forwarded-host': req.headers.host || '',
      'x-forwarded-proto': 'https',
      // Skip ngrok free browser interstitial for media fetches
      'ngrok-skip-browser-warning': '1',
    };
    if (req.headers.authorization) headers.authorization = req.headers.authorization;
    if (req.headers['content-type']) headers['content-type'] = req.headers['content-type'];
    if (req.headers.range) headers.range = req.headers.range;

    // Long timeout for media; streaming can take a while
    const mediaTimeout = isMediaProxy ? 0 : 25000;

    const clientReq = transport.request(targetUrl, { method: req.method, headers }, (backendRes) => {
      const responseHeaders = { ...backendRes.headers };
      responseHeaders['cache-control'] = 'no-store, no-cache, must-revalidate, max-age=0';
      responseHeaders['access-control-allow-origin'] = '*';
      responseHeaders['access-control-expose-headers'] = 'Content-Length, Content-Range, Accept-Ranges, Content-Disposition, Content-Type';
      responseHeaders['access-control-allow-methods'] = 'GET, HEAD, OPTIONS';
      // Avoid compressed body issues with range streaming
      delete responseHeaders['content-encoding'];
      res.writeHead(backendRes.statusCode || 502, responseHeaders);
      backendRes.pipe(res);
    });
    if (mediaTimeout > 0) {
      clientReq.setTimeout(mediaTimeout, () => clientReq.destroy(new Error('Backend request timed out')));
    }
    clientReq.on('error', (error) => {
      if (!res.headersSent) {
        sendJson(res, 502, {
          error: 'Bad Gateway',
          message: 'Could not connect to the ngrok tunnel backend.',
          detail: String(error?.message || error),
        });
      } else {
        res.destroy(error);
      }
    });
    if (['POST', 'PUT', 'PATCH'].includes(req.method)) req.pipe(clientReq);
    else clientReq.end();
  } catch (fatalError) {
    console.error('Unhandled error in Vercel handler:', fatalError);
    if (!res.headersSent) {
      sendJson(res, 503, {
        error: 'Service temporarily unavailable',
        message: String(fatalError?.message || 'Unexpected error in Vercel handler'),
      });
    }
  }
}
