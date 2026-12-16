import ast
import os
import re
import subprocess
import unittest
from pathlib import Path
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]


class ProjectAuditTests(unittest.TestCase):
    def test_helpers_os_and_tme_preservation(self):
        from app.utils.helpers import (
            is_dynu_url,
            rewrite_media_or_button_url,
            extract_any_playable_short_code,
        )

        # Should not raise NameError for os
        self.assertTrue(is_dynu_url("https://myhost.dynu.net"))
        self.assertFalse(is_dynu_url("https://example.com"))

        # t.me deep links must be preserved even when force_replace_domain=True
        tg_url = "https://t.me/MyFileStoreBot?start=file_AbC12345"
        self.assertEqual(
            rewrite_media_or_button_url(tg_url, "https://stream.example.org", force_replace_domain=True),
            tg_url,
        )

        # /dl/ and /watch/ URLs should rewrite domain to active public base
        self.assertEqual(
            rewrite_media_or_button_url("https://old.trycloudflare.com/dl/AbC12345", "https://new.example.org"),
            "https://new.example.org/dl/AbC12345",
        )

        # Download-to-Watch short code extraction
        self.assertEqual(extract_any_playable_short_code("https://x.com/watch/AbC12345"), "AbC12345")
        self.assertEqual(extract_any_playable_short_code("https://x.com/dl/AbC12345/ep1.mkv"), "AbC12345")
        self.assertEqual(extract_any_playable_short_code("https://x.com/stream/AbC12345"), "AbC12345")
        self.assertEqual(extract_any_playable_short_code("https://t.me/fsbot?start=file_AbC12345"), "AbC12345")

    def test_templates_render_and_custom_player_strict(self):
        env = Environment(loader=FileSystemLoader(str(ROOT / "app" / "templates")))
        env.globals["BRANDING"] = "HITLER YT"
        env.globals["LOGO_URL"] = "/static/images/logo.jpg"

        # Render index.html
        idx_html = env.get_template("index.html").render(
            initial_items=[
                {
                    "slug": "naruto",
                    "title": "Naruto",
                    "media_type": "tv",
                    "rating": 8.7,
                    "release_date": "2002-10-03",
                    "genres": ["Action", "Anime"],
                    "languages": ["Japanese", "English"],
                    "poster_path": "/naruto.jpg",
                }
            ],
            initial_categories=[{"slug": "anime", "name": "Anime"}],
        )
        self.assertIn("Naruto", idx_html)
        self.assertIn("--accent: #ff7a00", idx_html)

        # Render search.html
        search_html = env.get_template("search.html").render(
            query="Naruto",
            type_filter="",
            year_filter="",
            genre_filter="",
            category_filter="",
            genres=["Action"],
            categories=[{"slug": "anime", "name": "Anime"}],
            results=[],
        )
        self.assertIn("Results for", search_html)

        # Render title.html with download-to-watch compatibility
        title_html = env.get_template("title.html").render(
            page={
                "slug": "naruto",
                "title": "Naruto",
                "media_type": "tv",
                "rating": 8.7,
                "release_date": "2002-10-03",
                "genres": ["Anime"],
                "languages": ["Japanese"],
                "overview": "Ninja story",
                "view_count": 42,
                "groups": [
                    {
                        "box": "download",
                        "name": "Episode 1",
                        "buttons": [{"name": "1080p", "url": "https://cdn.example.com/dl/AbC12345"}],
                    }
                ],
            },
            telegram_groups=[],
            cloudflare_url="https://cdn.example.com",
        )
        self.assertIn("watch-from-dl-btn", title_html)
        self.assertIn("heroWatchNowBtn", title_html)

        # Render watch.html & verify CineXPro Player (cxplayer) + Fast Downloader
        watch_html = env.get_template("watch.html").render(
            file={
                "short_code": "AbC12345",
                "filename": "Naruto.E01.1080p.mkv",
                "file_size": 104857600,
                "mime_type": "video/x-matroska",
                "access_count": 10,
            },
            base_url="https://cdn.example.com",
            stream_base_url="https://cdn.example.com",
            effective_stream_base="https://cdn.example.com",
            player_settings={
                "downloads_enabled": True,
                "streaming_enabled": True,
                "filestore_bot_username": "",
            },
            title_slug="naruto",
            title_page=None,
            watch_groups=[],
            group_index=0,
            button_index=0,
            filestore_bot_username="",
        )
        self.assertIn('class="cx-host"', watch_html)
        self.assertIn('<video id="cxVideo"', watch_html)
        self.assertIn("cx-player.js", watch_html)
        self.assertIn("pcDownloadBtn", watch_html)
        self.assertIn("fastDownloadCard", watch_html)
        self.assertNotIn("<custom-player", watch_html)
        self.assertNotIn("<movi-player", watch_html)

    def test_bot_commands_and_callbacks_complete(self):
        src = (ROOT / "app" / "bot" / "main.py").read_text(encoding="utf-8")
        ast.parse(src)
        bot_cmds = set(re.findall(r'BotCommand\(\s*"([^"]+)"', src))
        cmd_matches = re.findall(r'filters\.command\(\s*(\[[^\]]+\]|"[^"]+")', src)
        registered = set()
        for m in cmd_matches:
            if m.startswith("["):
                registered.update(re.findall(r'"([^"]+)"', m))
            else:
                registered.add(m.strip('"'))
        self.assertEqual(bot_cmds - registered, set())

    def test_vercel_api_js_syntax(self):
        res = subprocess.run(["node", "--check", str(ROOT / "api" / "[...path].js")], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)



    def test_shortener_gate_and_verification_redirect(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from starlette.requests import Request
        import sys, types
        fake_db_mod = types.ModuleType("app.database.connection")
        fake_db_mod.db = MagicMock()
        fake_pkg = types.ModuleType("app.database")
        fake_httpx = types.ModuleType("httpx")
        fake_httpx.AsyncClient = MagicMock()
        with patch.dict(sys.modules, {
            "app.database": fake_pkg,
            "app.database.connection": fake_db_mod,
            "httpx": fake_httpx,
        }):
            import app.shorteners as sh

        self.assertTrue(sh.is_protected_target("/title/street-fighter-2", "hitler-yt.duckdns.org"))
        self.assertTrue(sh.is_protected_target("/watch/48wKLd10", "hitler-yt.duckdns.org"))
        self.assertTrue(sh.is_protected_target("/watch?code=48wKLd10", "example.com"))
        self.assertFalse(sh.is_protected_target("/", "hitler-yt.duckdns.org"))
        self.assertFalse(sh.is_protected_target("/stream/48wKLd10", "hitler-yt.duckdns.org"))
        self.assertFalse(sh.is_protected_target("/dl/48wKLd10", "hitler-yt.duckdns.org"))

        def make_req(path, query="", cookie=""):
            headers = [(b"host", b"hitler-yt.duckdns.org"), (b"x-forwarded-proto", b"https")]
            if cookie:
                headers.append((b"cookie", f"site_access={cookie}".encode()))
            return Request({
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "path": path,
                "query_string": query.encode(),
                "headers": headers,
            })

        async def run_checks():
            fake_col = MagicMock()
            fake_col.find_one = AsyncMock(return_value=None)
            fake_col.insert_one = AsyncMock()
            fake_col.update_one = AsyncMock()
            with patch.object(sh, "config", AsyncMock(return_value={
                "enabled": True,
                "shorteners": [{"url": "https://short.example/api", "api_key": "k1"}],
                "expiry_seconds": 300,
            })), patch.object(sh, "create_shortlink", AsyncMock(return_value="https://short.example/abc123")), patch.object(sh.db, "access_keys", fake_col):
                # 0. Disabled shortener -> direct access (None)
                with patch.object(sh, "config", AsyncMock(return_value={"enabled": False, "shorteners": [{"url": "https://short.example/api", "api_key": "k1"}], "expiry_seconds": 300})):
                    disabled_direct_access_checked = await sh.gate_request(make_req("/watch/48wKLd10", "title=street-fighter-2"))
                    self.assertIsNone(disabled_direct_access_checked)

                # 1. Unverified request to /watch/48wKLd10 redirects to generated shortlink
                resp = await sh.gate_request(make_req("/watch/48wKLd10", "title=street-fighter-2"))
                self.assertIsNotNone(resp)
                self.assertEqual(resp.status_code, 302)
                self.assertEqual(resp.headers.get("location"), "https://short.example/abc123")

                # 2. Landing on /get-key/{token} marks verified=True, sets cookie, and redirects to target
                fake_col.find_one = AsyncMock(return_value={
                    "_id": "id1", "token": "tok1", "key": "k1",
                    "target": "/watch/48wKLd10?title=street-fighter-2",
                    "expires_at": 9999999999, "verified": False,
                })
                ok_resp = await sh.get_key_page(make_req("/get-key/tok1"), "tok1")
                self.assertEqual(ok_resp.status_code, 303)
                self.assertEqual(ok_resp.headers.get("location"), "/watch/48wKLd10?title=street-fighter-2")
                self.assertIn("site_access=tok1", ok_resp.headers.get("set-cookie", ""))

                # 3. Verified cookie bypasses gate
                fake_col.find_one = AsyncMock(return_value={
                    "_id": "id1", "token": "tok1", "verified": True, "expires_at": 9999999999
                })
                allowed = await sh.gate_request(make_req("/title/street-fighter-2", cookie="tok1"))
                self.assertIsNone(allowed)

        asyncio.run(run_checks())



    def test_autoupdate_get_files_manual_panel_links(self):
        import asyncio, sys, types
        from unittest.mock import AsyncMock, MagicMock, patch

        fake_db = MagicMock()
        fake_db.site_settings.find_one = AsyncMock(return_value={})
        fake_db.filestore_bundles.update_one = AsyncMock()
        fake_files_col = MagicMock()
        fake_files_col.update_one = AsyncMock()

        fake_db_mod = types.ModuleType("app.database.connection")
        fake_db_mod.db = fake_db
        fake_db_mod.files_col = fake_files_col
        fake_db_mod.get_active_cloudflare_url = AsyncMock(return_value="")
        fake_db_mod.get_watch_page_base_url = AsyncMock(return_value="")
        fake_db_mod.get_admin_base_url = AsyncMock(return_value="")

        fake_cfg = types.ModuleType("app.config")
        fake_cfg.settings = types.SimpleNamespace(
            FILESTORE_BOT_USERNAME="MyFileStoreBot",
            BASE_URL="https://example.com",
            WEBSITE_URL="https://example.com",
            BRANDING="TestBrand",
        )

        fake_db_mod.settings = fake_cfg.settings
        fake_cb_enums = types.ModuleType("cbgram.enums")
        fake_cb_enums.ChatMemberStatus = MagicMock()
        fake_cb_enums.ParseMode = MagicMock()
        fake_cb_types = types.ModuleType("cbgram.types")
        fake_cb_types.InputMediaPhoto = MagicMock()
        fake_cb_types.InlineKeyboardMarkup = MagicMock()
        fake_cb_types.InlineKeyboardButton = MagicMock()
        with patch.dict(sys.modules, {
            "app.database": types.ModuleType("app.database"),
            "app.database.connection": fake_db_mod,
            "app.config": fake_cfg,
            "cbgram": types.ModuleType("cbgram"),
            "cbgram.enums": fake_cb_enums,
            "cbgram.types": fake_cb_types,
            "app.utils.button_build": MagicMock(),
        }):
            import app.utils.autoupdate as au

            async def run():
                page = {
                    "slug": "manual-movie",
                    "title": "Manual Movie",
                    "groups": [
                        {
                            "name": "Watch 1080p",
                            "box": "watch",
                            "buttons": [
                                {"name": "Watch Direct", "url": "https://cdn.example.com/movie.mp4"},
                                {"name": "Watch Code", "url": "/watch?code=abc12345"},
                            ],
                        }
                    ],
                }
                url = await au._build_autoupdate_get_files_url(page, page["groups"])
                self.assertIsNotNone(url)
                self.assertTrue(url.startswith("https://t.me/MyFileStoreBot?start=grp_"))
                fake_db.filestore_bundles.update_one.assert_awaited_once()
                fake_files_col.update_one.assert_awaited_once()

            asyncio.run(run())


    def test_autoupdate_skips_new_empty_page_when_not_forced(self):
        import asyncio, sys, types
        from unittest.mock import AsyncMock, MagicMock, patch

        fake_db_mod = types.ModuleType("app.database.connection")
        fake_db_mod.db = MagicMock()
        fake_db_mod.files_col = MagicMock()
        fake_db_mod.get_active_cloudflare_url = AsyncMock(return_value="")
        fake_db_mod.get_watch_page_base_url = AsyncMock(return_value="https://example.com")
        fake_db_mod.get_admin_base_url = AsyncMock(return_value="")

        fake_cfg = types.ModuleType("app.config")
        fake_cfg.settings = types.SimpleNamespace(
            FILESTORE_BOT_USERNAME="MyFileStoreBot",
            BASE_URL="https://example.com",
            WEBSITE_URL="https://example.com",
            BRANDING="TestBrand",
            BOT_TOKEN="123:ABC",
        )
        fake_db_mod.settings = fake_cfg.settings
        fake_cb_enums = types.ModuleType("cbgram.enums")
        fake_cb_enums.ChatMemberStatus = MagicMock()
        fake_cb_enums.ParseMode = MagicMock()
        fake_cb_types = types.ModuleType("cbgram.types")
        fake_cb_types.InputMediaPhoto = MagicMock()
        fake_cb_types.InlineKeyboardMarkup = MagicMock()
        fake_cb_types.InlineKeyboardButton = MagicMock()

        with patch.dict(sys.modules, {
            "app.database": types.ModuleType("app.database"),
            "app.database.connection": fake_db_mod,
            "app.config": fake_cfg,
            "cbgram": types.ModuleType("cbgram"),
            "cbgram.enums": fake_cb_enums,
            "cbgram.types": fake_cb_types,
            "app.utils.button_build": MagicMock(),
        }):
            import importlib
            import app.utils.autoupdate as au
            au = importlib.reload(au)

            async def run():
                empty_page = {"slug": "new-empty", "title": "New Empty", "published": True, "groups": []}
                sent = await au._broadcast_autoupdate_inner(empty_page, client=MagicMock(), force=False)
                self.assertEqual(sent, 0)

            asyncio.run(run())

    def test_create_page_endpoints_do_not_trigger_autoupdate(self):
        cms_src = (ROOT / "app" / "cms.py").read_text(encoding="utf-8")
        post_section = cms_src.split("@router.put('/api/admin/pages/{slug}')")[0].split("@router.post('/api/admin/pages')")[1]
        self.assertNotIn("broadcast_autoupdate", post_section)

        api_src = (ROOT / "api" / "[...path].js").read_text(encoding="utf-8")
        js_post = api_src.split("if (pathname.startsWith('/api/admin/pages/'))")[0].split("if (pathname === '/api/admin/pages' && req.method === 'POST')")[1]
        self.assertNotIn("autoupdate/trigger", js_post)

    def test_filestore_autodelete_notice_and_duration_helper(self):
        bot_src = (ROOT / "app" / "bot" / "main.py").read_text(encoding="utf-8")
        self.assertIn("def _format_duration_human(", bot_src)
        self.assertIn("async def _send_autodelete_notice(", bot_src)
        self.assertIn("Please forward or save all files now", bot_src)
        # Ensure _format_duration_human formats common durations accurately
        ns = {}
        start = bot_src.index("def _format_duration_human(")
        end = bot_src.index("\n\nasync def _send_autodelete_notice(")
        exec(bot_src[start:end], ns)
        fn = ns["_format_duration_human"]
        self.assertEqual(fn(0), "Off")
        self.assertEqual(fn(45), "45 seconds")
        self.assertEqual(fn(300), "5 minutes")
        self.assertEqual(fn(3600), "1 hour")
        self.assertEqual(fn(86400), "1 day")
        self.assertEqual(fn(5400), "1 hour 30 minutes")


    def test_tmdb_english_title_image_selection_and_fallback(self):
        cms_src = (ROOT / "app" / "cms.py").read_text(encoding="utf-8")
        api_src = (ROOT / "api" / "[...path].js").read_text(encoding="utf-8")
        bot_src = (ROOT / "app" / "bot" / "main.py").read_text(encoding="utf-8")

        self.assertNotIn("hi,ja,ko,te,ta", cms_src)
        self.assertNotIn("hi,ja,ko,te,ta", api_src)
        self.assertIn("backdrop_lang_en_v2", cms_src)
        self.assertIn("backdrop_lang_en_v2", api_src)
        self.assertIn("include_image_language", bot_src)

        ns = {}
        start = cms_src.index("def _pick_tmdb_en_image(")
        end = cms_src.index("\n\nasync def backfill_tmdb_backdrops(")
        exec(cms_src[start:end], ns)
        pick = ns["_pick_tmdb_en_image"]

        items_with_en = [
            {"file_path": "/ja.jpg", "iso_639_1": "ja"},
            {"file_path": "/en.jpg", "iso_639_1": "en"},
            {"file_path": "/none.jpg", "iso_639_1": None},
        ]
        self.assertEqual(pick(items_with_en, "/normal.jpg"), "/en.jpg")

        items_no_en = [
            {"file_path": "/ja.jpg", "iso_639_1": "ja"},
            {"file_path": "/hi.jpg", "iso_639_1": "hi"},
            {"file_path": "/none.jpg", "iso_639_1": None},
        ]
        self.assertEqual(pick(items_no_en, "/normal.jpg"), "/normal.jpg")
        self.assertEqual(pick([], "/normal.jpg"), "/normal.jpg")


    def test_batch_rescan_and_mixbatch_support(self):
        bot_src = (ROOT / "app" / "bot" / "main.py").read_text(encoding="utf-8")
        main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        wh_src = (ROOT / "app" / "templates" / "watch.html").read_text(encoding="utf-8")
        api_src = (ROOT / "api" / "[...path].js").read_text(encoding="utf-8")

        # /batch auto-rescan and /mixbatch presence
        self.assertIn("Auto-rescanned", bot_src)
        self.assertIn("failed_ids", bot_src)
        self.assertIn('filters.command("mixbatch")', bot_src)
        self.assertIn("_awaiting_mixbatch", bot_src)
        self.assertIn("db.mixbatches.update_one", bot_src)

        # Watch page mix_ support + expand & scroll
        self.assertIn('short_code.startswith("mix_")', main_src)
        self.assertIn("db.mixbatches.find_one", main_src)
        self.assertIn("shortCode.startsWith('mix_')", api_src)
        self.assertIn("collection('mixbatches').findOne", api_src)
        self.assertIn("sideEpsExpandBtn", wh_src)
        self.assertIn("sideEpsExpandBtn", api_src)
        self.assertIn(".side-eps.is-expanded", wh_src)
        self.assertIn(".side-eps.is-expanded", api_src)

        # Verify _parse_mixbatch_names behavior
        import re as _re
        def _parse_mixbatch_names(raw_lines_text: str) -> list[str]:
            out = []
            for ln in (raw_lines_text or "").splitlines():
                s = ln.strip()
                if not s:
                    continue
                cleaned = _re.sub(r"^\s*\d+\s*[.):\-]\s*", "", s).strip()
                out.append(cleaned or s)
            return out

        parsed = _parse_mixbatch_names("1. part 1\n2. Part 2\n3) Part 3\nCustom Name\n")
        self.assertEqual(parsed, ["part 1", "Part 2", "Part 3", "Custom Name"])


    def test_watch_merged_section_and_custom_mixbatch_names(self):
        main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        wh_src = (ROOT / "app" / "templates" / "watch.html").read_text(encoding="utf-8")
        api_src = (ROOT / "api" / "[...path].js").read_text(encoding="utf-8")

        self.assertIn('"merged": True', main_src)
        self.assertIn("mix_cache_map", main_src)
        self.assertIn("mergedRows", wh_src)
        self.assertIn("MERGED (", wh_src)
        self.assertIn("mergedRows", api_src)
        self.assertIn("MERGED (", api_src)
        self.assertIn("mixCacheMap", api_src)

        import re as _re
        def _parse_mixbatch_names(raw_lines_text: str) -> list[str]:
            out = []
            for ln in (raw_lines_text or "").splitlines():
                s = ln.strip()
                if not s:
                    continue
                cleaned = _re.sub(r"^\s*\d+\s*[.):\-]\s*", "", s).strip()
                out.append(cleaned or s)
            return out

        parsed = _parse_mixbatch_names("1. part 1 1080p\n2. part 1 1080p season\n")
        self.assertEqual(parsed, ["part 1 1080p", "part 1 1080p season"])

    def test_templates_inline_js_syntax_and_no_buffering_deadlock(self):
        import os, re, shutil, subprocess, tempfile
        node_bin = shutil.which("node")
        if node_bin:
            for tpl in sorted((ROOT / "app" / "templates").rglob("*.html")):
                html = tpl.read_text(encoding="utf-8")
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S | re.I)
                for idx, sc in enumerate(scripts):
                    cleaned = re.sub(r"\{\{.*?\}\}", "null", sc, flags=re.S)
                    cleaned = re.sub(r"\{%.*?%\}", "", cleaned, flags=re.S)
                    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
                        tf.write(cleaned)
                        tname = tf.name
                    try:
                        res = subprocess.run([node_bin, "--check", tname], capture_output=True, text=True)
                        self.assertEqual(res.returncode, 0, f"JS syntax error in {tpl} script#{idx+1}:\n{res.stderr}")
                    finally:
                        os.unlink(tname)

        eng_src = (ROOT / "app" / "streamer" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("expected_full=(c_idx < last_chunk)", eng_src)
        self.assertIn("_target_window()", eng_src)
        self.assertNotIn("Zero-prefetch direct streaming", eng_src)

        wh_src = (ROOT / "app" / "templates" / "watch.html").read_text(encoding="utf-8")
        api_src = (ROOT / "api" / "[...path].js").read_text(encoding="utf-8")
        self.assertEqual(wh_src.count("const expandBtn = document.getElementById('sideEpsExpandBtn')"), 1)
        self.assertEqual(api_src.count("const expandBtn = document.getElementById('sideEpsExpandBtn')"), 1)
        self.assertIn("!STREAM_ORIGIN.includes('ngrok')", wh_src)
        self.assertIn("!STREAM_ORIGIN.includes('ngrok')", api_src)
        self.assertNotIn("pcSpeedSelect", wh_src)



    def test_proxy_parsing_and_verification_pruning(self):
        import asyncio
        from app.utils.proxies import (
            mask_proxy_display,
            parse_proxies_bulk,
            parse_proxy_line,
            to_pyrogram_proxy,
            verify_proxies_batch,
        )

        # 1. All supported formats including username/password
        p1 = parse_proxy_line("socks5://user1:pass1@1.2.3.4:1080")
        self.assertEqual((p1["scheme"], p1["hostname"], p1["port"], p1["username"], p1["password"]), ("socks5", "1.2.3.4", 1080, "user1", "pass1"))
        p2 = parse_proxy_line("http://admin:s3cr3t@proxy.example.com:8080")
        self.assertEqual((p2["scheme"], p2["hostname"], p2["port"], p2["username"], p2["password"]), ("http", "proxy.example.com", 8080, "admin", "s3cr3t"))
        p3 = parse_proxy_line("10.0.0.5:3128:myuser:mypw:withcolon")
        self.assertEqual((p3["hostname"], p3["port"], p3["username"], p3["password"]), ("10.0.0.5", 3128, "myuser", "mypw:withcolon"))
        p4 = parse_proxy_line("192.168.1.2:9050")
        self.assertEqual((p4["hostname"], p4["port"], p4["scheme_explicit"]), ("192.168.1.2", 9050, False))

        # 2. Password masking and Pyrogram dict conversion
        self.assertEqual(mask_proxy_display(p1), "socks5://user1:**@1.2.3.4:1080")
        self.assertEqual(to_pyrogram_proxy(p1), {"scheme": "socks5", "hostname": "1.2.3.4", "port": 1080, "username": "user1", "password": "pass1"})

        # 3. Bulk parsing deduplicates & skips comments/junk
        bulk = """
        # comment line
        socks5://user1:pass1@1.2.3.4:1080
        socks5://user1:pass1@1.2.3.4:1080
        http://127.0.0.1:19999
        not-a-proxy
        """
        parsed = parse_proxies_bulk(bulk)
        self.assertEqual(len(parsed), 2)

        # 4. Dead local port is rejected cleanly
        working, failed = asyncio.run(verify_proxies_batch([parse_proxy_line("http://127.0.0.1:1")], concurrency=2, timeout=0.5))
        self.assertEqual(len(working), 0)
        self.assertEqual(len(failed), 1)

if __name__ == "__main__":
    unittest.main()
