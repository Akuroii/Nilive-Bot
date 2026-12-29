"""The template row contract: two editors, two contracts, one route.

`POST /api/embedbuilder/template/save` is shared by the old page
(`manage/embedbuilder.html`) and the new block editor, so it has to be two
contracts in one place:

  * **no marker** — the old editor's contract, byte-for-byte what `main`
    writes: the document is built from a fixed key list, action menus go
    through the server's normalisation, and nothing the caller invents is
    stored. `tests/test_embedbuilder_old_editor_diff.py` pins this against
    fixtures captured from `main` itself.
  * **`X-Nero-Editor: 1`** — the new editor's contract: the same
    normalisation, plus keys preserved from the row this save *replaces*.
    Preserved keys never come from the request, so a request cannot inject a
    field the row did not already have, and `guild_id` is never stored.

`GET /embedbuilder/template/<name>` reports the stored shape (`legacy_shape`)
and the row itself (`raw`), so the editor can prove an unchanged save changes
nothing.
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

NEW_EDITOR = {"X-Nero-Editor": "1"}


class _Base(unittest.IsolatedAsyncioTestCase):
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

    def save(self, body, new_editor=False):
        headers = {"X-CSRF-Token": "row-csrf"}
        if new_editor:
            headers.update(NEW_EDITOR)
        return self.client.post("/api/embedbuilder/template/save", json=body, headers=headers)

    def get(self, name):
        return self.client.get(f"/api/embedbuilder/template/{name}",
                               headers={"X-CSRF-Token": "row-csrf"}).get_json()

    def stored(self, name):
        found = rows("SELECT data FROM embed_templates WHERE name = ?", (name,))
        return json.loads(found[0][0]) if found else None

    def store_row(self, name, doc):
        execute("INSERT OR REPLACE INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
                (self.guild_id, name, json.dumps(doc)))


MENU_ROW = {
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
            {"value": "help", "label": "Help", "action_set_id": "set_help",
             "emoji": "", "option_note": "keep"},
        ],
    }],
    "action_sets": [{
        "id": "set_help",
        "name": "Help",
        "actions": [{
            "type": "send_message", "message": "Here to help.",
            "public": True, "allow_role_mentions": False, "colour": "blurple",
            "action_note": "keep",
        }],
    }],
}


class TestOldEditorContract(_Base):
    """No marker: this must be exactly what `main` stores."""

    async def test_unknown_top_level_keys_are_dropped(self):
        body = {
            "name": "Shot Pure",
            "content": "hello",
            "embeds": [{"title": "T", "custom_border": "glow"}],
            "buttons": [],
            "select_menus": [],
            "panel_config": {"exclusive": 0},
            "row_owner_note": "do not lose me",
            "future_field": {"nested": [1, 2, 3]},
            "guild_id": 42,
            "schema_version": 9,
        }
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        stored = self.stored("shot pure")
        self.assertEqual(set(stored), {"content", "embeds", "buttons", "select_menus", "panel_config"})
        self.assertNotIn("row_owner_note", stored)
        self.assertNotIn("guild_id", stored)
        self.assertNotIn("schema_version", stored)
        # The embed itself is stored as sent (main never rewrites an embed).
        self.assertEqual(stored["embeds"][0]["custom_border"], "glow")

    async def test_action_menus_are_normalised_by_the_server(self):
        body = dict(MENU_ROW, name="Shot Menu")
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        stored = self.stored("shot menu")
        menu = stored["action_select_menus"][0]
        self.assertEqual(menu["id"], "act_next")
        self.assertEqual(menu["min_values"], 1)
        self.assertEqual(menu["max_values"], 1, "the server owns the limits")
        self.assertEqual(menu["row_index"], 0)
        self.assertNotIn("keep_me", menu)
        option = menu["options"][0]
        self.assertNotIn("emoji", option, "an empty emoji is not a stored field")
        self.assertNotIn("option_note", option)
        action = stored["action_sets"][0]["actions"][0]
        self.assertNotIn("action_note", action)
        self.assertNotIn("guild_id", stored["action_sets"][0])

    async def test_flat_flag_does_nothing_without_the_marker(self):
        body = {
            "name": "Shot Flat",
            "flat": True,
            "title": "Welcome",
            "description": "Read the rules.",
            "odd_key": {"a": 1},
        }
        response = self.save(body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        stored = self.stored("shot flat")
        self.assertIn("embeds", stored, "main has no flat handling, so neither do we")
        self.assertEqual(stored["embeds"], [])
        self.assertNotIn("title", stored)
        self.assertNotIn("odd_key", stored)

    async def test_old_editor_payload_is_unchanged(self):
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
        stored = self.stored("old style")
        self.assertEqual(stored["content"], "Pick a role")
        self.assertEqual(stored["embeds"], [{"title": "Roles", "color": 0x7C5CBF}])
        self.assertEqual(stored["buttons"][0]["role_id"], "2002")
        self.assertNotIn("flat", stored)
        self.assertNotIn("name", stored)


class TestNewEditorContract(_Base):
    """With the marker: normalise, then keep what the replaced row had."""

    async def test_a_shape_the_server_owns_is_normalised_even_here(self):
        self.store_row("kept menu", dict(MENU_ROW, action_select_menus=[{
            "id": "act_next", "placeholder": "What next?", "min_values": 1,
            "max_values": 2, "row_index": 0, "keep_me": "yes",
            "options": [{"value": "help", "label": "Help", "action_set_id": "set_help",
                         "emoji": "", "option_note": "keep"}],
        }]))
        response = self.save(dict(MENU_ROW, name="Kept Menu"), new_editor=True)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        stored = self.stored("kept menu")
        menu = stored["action_select_menus"][0]
        # Normalisation wins for everything the server owns...
        self.assertEqual(menu["max_values"], 1)
        self.assertEqual(menu["id"], "act_next")
        self.assertEqual(menu["row_index"], 0)
        # ...and what only the row had comes back.
        self.assertEqual(menu["keep_me"], "yes")
        self.assertEqual(menu["options"][0]["option_note"], "keep")
        self.assertEqual(menu["options"][0]["emoji"], "")
        self.assertEqual(stored["action_sets"][0]["actions"][0]["action_note"], "keep")

    async def test_preserved_keys_come_from_the_row_not_the_request(self):
        self.store_row("existing", {"content": "a", "embeds": [], "buttons": [],
                                    "select_menus": [], "panel_config": {},
                                    "row_owner_note": "kept from the row"})
        injected = {
            "name": "Existing",
            "content": "b",
            "embeds": [],
            "buttons": [],
            "select_menus": [],
            "panel_config": {},
            "row_owner_note": "REPLACED BY THE REQUEST",
            "brand_new_key": "should never be stored",
            "guild_id": 42,
        }
        response = self.save(injected, new_editor=True)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        stored = self.stored("existing")
        self.assertEqual(stored["content"], "b")
        self.assertEqual(stored["row_owner_note"], "kept from the row")
        self.assertNotIn("brand_new_key", stored)
        self.assertNotIn("guild_id", stored)

    async def test_a_first_save_has_nothing_to_preserve(self):
        body = {
            "name": "Brand New",
            "content": "x",
            "embeds": [],
            "buttons": [],
            "select_menus": [],
            "panel_config": {},
            "invented": {"deep": True},
        }
        response = self.save(body, new_editor=True)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        stored = self.stored("brand new")
        self.assertEqual(set(stored), {"content", "embeds", "buttons", "select_menus", "panel_config"})

    async def test_guild_id_is_never_stored_from_anywhere(self):
        self.store_row("leaky", {"content": "", "embeds": [], "buttons": [],
                                 "select_menus": [], "panel_config": {}, "guild_id": 7})
        response = self.save({"name": "Leaky", "content": "z", "embeds": [], "buttons": [],
                              "select_menus": [], "panel_config": {},
                              "action_sets": [{"id": "set_x", "name": "X", "guild_id": 7,
                                               "actions": [{"type": "send_message",
                                                            "message": "m", "public": True}]}]},
                             new_editor=True)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        raw = rows("SELECT data FROM embed_templates WHERE name = 'leaky'")[0][0]
        self.assertNotIn("guild_id", raw)

    async def test_flat_row_stays_flat_and_keeps_the_row_s_extras(self):
        self.store_row("legacy flat", {"title": "Welcome", "description": "Read the rules.",
                                       "odd_key": {"a": 1}})
        body = {
            "name": "Legacy Flat",
            "flat": True,
            "title": "Welcome",
            "description": "Read the rules.",
            "supplied_key": "not from the row",
            "guild_id": 42,
        }
        response = self.save(body, new_editor=True)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))

        stored = self.stored("legacy flat")
        self.assertNotIn("embeds", stored, "a bare-embed row must not become a document")
        self.assertEqual(stored["title"], "Welcome")
        self.assertEqual(stored["odd_key"], {"a": 1})
        # A bare embed is stored as sent (main stores `embeds` as sent too);
        # what it must never carry is a guild id.
        self.assertEqual(stored["supplied_key"], "not from the row")
        self.assertNotIn("guild_id", stored)

        data = self.get("legacy flat")
        self.assertEqual(data["legacy_shape"], "flat")
        self.assertEqual(data["raw"], stored)

    async def test_raw_is_the_row_as_stored(self):
        self.store_row("raw probe", {"content": "c", "embeds": [], "buttons": [],
                                     "select_menus": [], "panel_config": {},
                                     "action_sets": [{"id": "s1", "name": "S",
                                                      "guild_id": 5,
                                                      "actions": [{"type": "send_message",
                                                                   "message": "m", "public": True}]}]})
        data = self.get("raw probe")
        self.assertEqual(data["raw"]["action_sets"][0]["guild_id"], 5, "raw is not sanitised")
        self.assertNotIn("guild_id", data["template"]["action_sets"][0], "the view is")


class TestBrokenRows(_Base):
    async def test_a_broken_row_is_reported_not_repaired(self):
        execute(
            "INSERT OR REPLACE INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
            (self.guild_id, "broken", "{not json"),
        )
        data = self.get("broken")
        self.assertIsNone(data["template"])
        self.assertEqual(
            rows("SELECT data FROM embed_templates WHERE name = 'broken'")[0][0], "{not json")
