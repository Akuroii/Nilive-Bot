"""The template row contract (round 6): what goes in comes back out.

`embed_templates.data` is the only copy of an owner's template. These tests
pin the two server-side guarantees the new editor relies on:

  1. `POST /embedbuilder/template/save` stores keys it has no field for,
     instead of rebuilding the document from a fixed list and dropping them.
  2. `GET /embedbuilder/template/<name>` says which shape the row is stored in
     (`legacy_shape`) and gives the row itself (`raw`), so the editor can
     prove an unchanged save changes nothing.
"""
import json
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ["OWNER_ID"] = "999999999"

from scripts.phase1_support import GUILD, USER, reset_database, rows, execute  # noqa: E402


class TestTemplateRowsSurvive(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        self.guild_id = GUILD
        self.user_id = USER
        import dashboard.app as dash
        self.app = dash.app
        self.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        execute(
            "INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
            "VALUES (?, ?, 'owner', 1)",
            (self.guild_id, self.user_id),
        )
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess.update(
                user={"id": str(self.user_id), "username": "RowOwner", "avatar": None},
                guild_id=self.guild_id,
                expires_at=time.time() + 7200,
                csrf_token="row-csrf",
            )

    def save(self, body):
        return self.client.post("/api/embedbuilder/template/save", json=body,
                                headers={"X-CSRF-Token": "row-csrf"})

    def get(self, name):
        return self.client.get(f"/api/embedbuilder/template/{name}",
                               headers={"X-CSRF-Token": "row-csrf"}).get_json()

    async def test_unknown_top_level_keys_are_stored(self):
        body = {
            "name": "Row Probe",
            "content": "hello",
            "embeds": [{
                "title": "T",
                "url": "https://example.com/title",
                "timestamp": "2026-02-11T09:30:00Z",
                "author": {"name": "Nero", "url": "https://example.com/nero",
                           "icon_url": "https://cdn.example/a.png",
                           "proxy_icon_url": "https://proxy.example/a.png"},
                "custom_border": "glow",
            }],
            "buttons": [],
            "select_menus": [],
            "panel_config": {"exclusive": 0, "theme": "dark"},
            "row_owner_note": "do not lose me",
            "future_field": {"nested": [1, 2, 3]},
        }
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        data = self.get("row probe")
        self.assertEqual(data["legacy_shape"], "wrapped")
        self.assertEqual(data["template"]["row_owner_note"], "do not lose me")
        self.assertEqual(data["template"]["future_field"], {"nested": [1, 2, 3]})
        self.assertEqual(data["template"]["panel_config"]["theme"], "dark")
        embed = data["template"]["embeds"][0]
        self.assertEqual(embed["url"], "https://example.com/title")
        self.assertEqual(embed["timestamp"], "2026-02-11T09:30:00Z")
        self.assertEqual(embed["author"]["url"], "https://example.com/nero")
        self.assertEqual(embed["author"]["proxy_icon_url"], "https://proxy.example/a.png")
        self.assertEqual(embed["custom_border"], "glow")
        # `raw` is the stored row itself, not a copy the editor has to guess.
        self.assertEqual(data["raw"], data["template"])

        stored = json.loads(rows("SELECT data FROM embed_templates WHERE name = 'row probe'")[0][0])
        self.assertEqual(stored, data["raw"])

    async def test_flat_row_stays_flat(self):
        body = {
            "name": "Flat Row",
            "flat": True,
            "title": "Welcome",
            "description": "Read the rules.",
            "color": "blurple",
            "author": "Nero",
            "footer": "Nero • 2026",
            "image": "https://cdn.example/big.png",
            "thumbnail": "https://cdn.example/thumb.png",
            "url": "https://example.com/welcome",
            "timestamp": "2026-01-02T03:04:05Z",
            "odd_key": {"a": 1},
        }
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        stored = json.loads(rows("SELECT data FROM embed_templates WHERE name = 'flat row'")[0][0])
        self.assertNotIn("embeds", stored, "a bare-embed row must not become a document")
        self.assertEqual(stored["title"], "Welcome")
        self.assertEqual(stored["color"], "blurple")
        self.assertEqual(stored["author"], "Nero")
        self.assertEqual(stored["footer"], "Nero • 2026")
        self.assertEqual(stored["odd_key"], {"a": 1})

        data = self.get("flat row")
        self.assertEqual(data["legacy_shape"], "flat")
        self.assertEqual(data["template"]["embeds"], [data["raw"]])
        self.assertEqual(data["template"]["content"], "")

    async def test_action_menus_are_stored_as_sent(self):
        body = {
            "name": "Menu Row",
            "content": "",
            "embeds": [],
            "buttons": [],
            "select_menus": [],
            "panel_config": {},
            "action_select_menus": [{
                "id": "act_next",
                "placeholder": "What next?",
                "min_values": 1,
                "max_values": 2,
                "row_index": 0,
                "keep_me": "yes",
                "options": [
                    {"value": "help", "label": "Help", "action_set_id": "set_help"},
                ],
            }],
            "action_sets": [{
                "id": "set_help",
                "name": "Help",
                "actions": [{
                    "type": "send_message", "message": "Here to help.",
                    "public": True, "allow_role_mentions": False, "colour": "blurple",
                }],
            }],
        }
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        data = self.get("menu row")
        menu = data["template"]["action_select_menus"][0]
        self.assertEqual(menu["max_values"], 2, "the menu's own min/max must not be rewritten")
        self.assertEqual(menu["row_index"], 0)
        self.assertEqual(menu["keep_me"], "yes")
        self.assertEqual(menu["options"][0]["action_set_id"], "set_help")
        action = data["template"]["action_sets"][0]["actions"][0]
        self.assertEqual(action["colour"], "blurple")
        self.assertNotIn("guild_id", data["template"]["action_sets"][0])

    async def test_old_editor_payload_is_unchanged(self):
        """The old page's own payload must store exactly what it used to."""
        body = {
            "name": "Old Style",
            "content": "Pick a role",
            "embeds": [{"title": "Roles", "color": 0x7C5CBF}],
            "buttons": [{"label": "Gamer", "role_id": "2002", "color": "green"}],
            "select_menus": [],
            "action_select_menus": [],
            "action_sets": [],
            "panel_config": {"exclusive": 0, "max_roles": 0, "require_confirmation": False},
        }
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        stored = json.loads(rows("SELECT data FROM embed_templates WHERE name = 'old style'")[0][0])
        self.assertEqual(stored["content"], "Pick a role")
        self.assertEqual(stored["embeds"], [{"title": "Roles", "color": 0x7C5CBF}])
        self.assertEqual(stored["buttons"][0]["role_id"], "2002")
        self.assertNotIn("flat", stored)
        self.assertNotIn("name", stored)

    async def test_a_broken_row_is_reported_not_repaired(self):
        execute(
            "INSERT OR REPLACE INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
            (self.guild_id, "broken", "{not json"),
        )
        data = self.get("broken")
        self.assertIsNone(data["template"])
        self.assertEqual(
            rows("SELECT data FROM embed_templates WHERE name = 'broken'")[0][0], "{not json")
