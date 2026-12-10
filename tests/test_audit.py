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

    def test_templates_render_and_movi_player_strict(self):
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

        # Render watch.html & verify strict Movi Player (no native <video> fallback tag)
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
        self.assertIn("<movi-player", watch_html)
        self.assertNotIn("<video id=", watch_html)
        self.assertIn("ensureServerTracks", watch_html)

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


if __name__ == "__main__":
    unittest.main()
