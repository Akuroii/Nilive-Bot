"""Footer / composer-shape regressions for the server-side paths (PR #196).

Covers the Embed Builder send + template save routes, /embed_send, and the
minigame template validation + engine.
"""
import asyncio
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ.setdefault("OWNER_ID", "999999999")

from scripts.phase1_support import GUILD, USER, reset_database, execute  # noqa: E402
import dashboard.app as dash  # noqa: E402
import cogs.embedbuilder as cog_module  # noqa: E402
from dashboard.api.minigames import _validate_embed  # noqa: E402
from utils.minigame_engine import MinigameEngine  # noqa: E402

ICON = "https://example.com/i.png"
ICON_ONLY = {"title": "t", "footer": {"icon_url": ICON}}
BAD_URL = {"title": "t", "footer": {"text": "f", "icon_url": "not a url"}}
# Exactly what the composer's cleanEmbedForPayload emits.
COMPOSER = {"title": "t", "color": 0, "author": {"name": "a"},
            "footer": {"text": "f", "icon_url": ICON},
            "image": {"url": "https://example.com/m.png"},
            "thumbnail": {"url": "https://example.com/n.png"}}


class Routes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(reset_database())
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        dash.app.config.update(TESTING=True)

    def setUp(self):
        self.client = dash.app.test_client()
        with self.client.session_transaction() as session:
            session["user"] = {"id": str(USER), "username": "test"}
            session["guild_id"] = GUILD
            session["expires_at"] = 9999999999
            session["csrf_token"] = "test-csrf"

    def save(self, name, embed):
        return self.client.post("/api/embedbuilder/template/save",
                                json={"name": name, "embeds": [embed]},
                                headers={"X-CSRF-Token": "test-csrf"}).get_json()

    def test_save_accepts_valid_and_round_trips(self):
        self.assertTrue(self.save("ok", COMPOSER)["success"])
        got = self.client.get("/api/embedbuilder/template/ok").get_json()
        self.assertEqual(got["template"]["embeds"][0]["footer"], COMPOSER["footer"])

    def test_save_rejects_bad_footers(self):
        for i, embed in enumerate((ICON_ONLY, BAD_URL, {"footer_icon": ICON})):
            body = self.save(f"bad{i}", embed)
            self.assertFalse(body["success"], embed)
            self.assertIn("footer", body["error"].lower())
            self.assertIsNone(self.client.get(f"/api/embedbuilder/template/bad{i}").get_json()["template"])

    def test_send_rejects_before_calling_discord(self):
        for embed in (ICON_ONLY, BAD_URL):
            data = {"channel_id": "123", "payload_json": json.dumps({"embeds": [embed]})}
            with patch("dashboard.api.embedbuilder._req.post") as post, \
                    patch.dict(os.environ, {"DISCORD_TOKEN": "x"}):
                resp = self.client.post("/api/embedbuilder/send", data=data,
                                        content_type="multipart/form-data",
                                        headers={"X-CSRF-Token": "test-csrf"})
            self.assertFalse(resp.get_json()["success"])
            self.assertIn("footer", resp.get_json()["error"].lower())
            post.assert_not_called()


class EmbedSend(unittest.TestCase):
    def send(self, doc):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        sent, replies = [], []

        async def run():
            with patch.object(cog_module, "DB_PATH", path):
                cog = cog_module.EmbedBuilder(types.SimpleNamespace())
                await cog.ensure_table()
                import aiosqlite
                async with aiosqlite.connect(path) as db:
                    await db.execute("INSERT INTO embed_templates VALUES (1,'n',?)", (json.dumps(doc),))
                    await db.commit()

                async def send(**kw):
                    sent.append(kw)

                async def reply(text, **kw):
                    replies.append(text)

                inter = types.SimpleNamespace(guild=types.SimpleNamespace(id=1),
                                              response=types.SimpleNamespace(send_message=reply))
                await cog.embed_send.callback(cog, inter, "n",
                                              types.SimpleNamespace(send=send, mention="#c"))

        asyncio.run(run())
        return sent, replies

    def test_composer_shape_is_sent_intact(self):
        sent, _ = self.send({"content": "", "embeds": [COMPOSER]})
        got = sent[0]["embeds"][0].to_dict()
        self.assertEqual(got["footer"], {"text": "f", "icon_url": ICON})
        self.assertEqual(got["color"], 0)
        self.assertEqual(got["author"], {"name": "a"})
        self.assertEqual(got["image"], COMPOSER["image"])
        self.assertEqual(got["thumbnail"], COMPOSER["thumbnail"])

    def test_legacy_flat_template_still_works(self):
        sent, _ = self.send({"title": "t", "color": "#ff0000", "footer": "f", "footer_icon": ICON})
        got = sent[0]["embeds"][0].to_dict()
        self.assertEqual(got["footer"], {"text": "f", "icon_url": ICON})
        self.assertEqual(got["color"], 0xFF0000)

    def test_invalid_footer_is_reported_not_sent(self):
        for embed in (ICON_ONLY, BAD_URL):
            sent, replies = self.send({"content": "", "embeds": [embed]})
            self.assertEqual(sent, [])
            self.assertIn("footer", replies[0].lower())


class Minigame(unittest.TestCase):
    def build(self, embed):
        engine = MinigameEngine.__new__(MinigameEngine)
        engine.mode = "live"
        engine.snapshot = {"embed": embed}
        return engine.build_embed().to_dict()

    def test_engine_renders_composer_shape(self):
        got = self.build(COMPOSER)
        self.assertEqual(got["footer"], {"text": "f", "icon_url": ICON})
        self.assertEqual(got["author"], {"name": "a"})
        self.assertEqual(got["image"], COMPOSER["image"])
        self.assertEqual(got["thumbnail"], COMPOSER["thumbnail"])

    def test_engine_keeps_legacy_strings(self):
        self.assertEqual(self.build({"footer": "f"})["footer"], {"text": "f"})

    def test_validation(self):
        self.assertIsNone(_validate_embed(COMPOSER))
        for embed in (ICON_ONLY, BAD_URL, {"footer": {"text": "f", "icon_url": "attachment://a.png"}}):
            self.assertIn("footer", _validate_embed(embed).lower())


if __name__ == "__main__":
    unittest.main()
