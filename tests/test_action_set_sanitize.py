"""`sanitize_template_action_sets` is `main`'s function, with `main`'s callers.

Round 6 taught it to keep extra keys on an action. That is behaviour every
caller inherits, so the new editor's needs moved into the save route instead
(behind its marker), and this file proves the function is back to dropping
what `main` dropped, for the callers that exist — and that there are only two.
"""
import ast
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
from utils.action_menus import sanitize_template_action_sets  # noqa: E402

SET_WITH_EXTRAS = [{
    "id": "set_help",
    "guild_id": 7,
    "name": "  Help  ",
    "extra_set_key": "drop me",
    "actions": [
        {"type": "send_message", "message": "Here to help.", "public": True,
         "allow_role_mentions": False, "colour": "blurple", "action_note": "drop me"},
    ],
}]


class TheFunctionItself(unittest.TestCase):
    def test_output_is_exactly_what_main_produced(self):
        cleaned, err = sanitize_template_action_sets(SET_WITH_EXTRAS)
        self.assertIsNone(err)
        self.assertEqual(cleaned, {
            "set_help": {
                "id": "set_help",
                "name": "Help",
                "actions": [{"type": "send_message", "message": "Here to help.",
                             "public": True, "allow_role_mentions": False}],
            },
        })
        self.assertNotIn("colour", cleaned["set_help"]["actions"][0])
        self.assertNotIn("action_note", cleaned["set_help"]["actions"][0])

    def test_a_foreign_guild_id_and_an_unknown_type_are_refused_or_stripped(self):
        cleaned, err = sanitize_template_action_sets(SET_WITH_EXTRAS)
        self.assertNotIn("guild_id", json.dumps(cleaned))
        bad, err = sanitize_template_action_sets([
            {"id": "x", "name": "X", "actions": [{"type": "exec_code", "message": "rm -rf"}]},
        ])
        self.assertIsNone(bad)
        self.assertIsNotNone(err)

    def test_the_application_has_exactly_two_callers(self):
        """A third caller must not appear without this test being revisited."""
        callers = []
        for path in (ROOT / "dashboard").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for owner in ast.walk(tree):
                if not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for node in ast.walk(owner):
                    if isinstance(node, ast.Call):
                        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                        if name == "sanitize_template_action_sets":
                            callers.append((str(path.relative_to(ROOT)), owner.name))
        self.assertEqual(sorted(callers), [
            ("dashboard/api/embedbuilder.py", "_template_doc_from_request"),
            ("dashboard/api/embedbuilder.py", "api_embedbuilder_get_template"),
        ])


class TheCallersBehaveAsBefore(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        import dashboard.app as dash
        self.app = dash.app
        self.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
                "VALUES (?, ?, 'owner', 1)", (GUILD, USER))
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": str(USER), "username": "SanitizeOwner"},
                           guild_id=GUILD, expires_at=time.time() + 7200, csrf_token="san-csrf")

    def save(self, body, new_editor=False):
        headers = {"X-CSRF-Token": "san-csrf"}
        if new_editor:
            headers["X-Nero-Editor"] = "1"
        return self.client.post("/api/embedbuilder/template/save", json=body, headers=headers)

    async def test_the_save_route_stores_the_sanitised_set_for_both_contracts(self):
        body = {
            "name": "Sanitize Probe",
            "content": "",
            "embeds": [],
            "buttons": [],
            "select_menus": [],
            "panel_config": {},
            "action_select_menus": [{
                "id": "act", "placeholder": "Pick", "min_values": 1, "max_values": 1,
                "options": [{"value": "help", "label": "Help", "action_set_id": "set_help"}],
            }],
            "action_sets": SET_WITH_EXTRAS,
        }
        for new_editor in (False, True):
            response = self.save(body, new_editor=new_editor)
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            stored = json.loads(rows("SELECT data FROM embed_templates WHERE name = 'sanitize probe'")[0][0])
            snapshot = stored["action_sets"][0]
            self.assertNotIn("guild_id", snapshot)
            self.assertNotIn("extra_set_key", snapshot)
            self.assertNotIn("action_note", snapshot["actions"][0], "sanitize drops it for both")
            self.assertEqual(snapshot["name"], "Help")

    async def test_the_load_route_sanitises_the_view_and_leaves_raw_alone(self):
        execute("INSERT OR REPLACE INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
                (GUILD, "raw set", json.dumps({"content": "", "embeds": [], "buttons": [],
                                               "select_menus": [], "panel_config": {},
                                               "action_sets": SET_WITH_EXTRAS})))
        data = self.client.get("/api/embedbuilder/template/raw set",
                               headers={"X-CSRF-Token": "san-csrf"}).get_json()
        self.assertNotIn("guild_id", json.dumps(data["template"]["action_sets"]))
        self.assertNotIn("action_note", json.dumps(data["template"]["action_sets"]))
        self.assertEqual(data["raw"]["action_sets"][0]["guild_id"], 7,
                         "raw is the row as stored, so the editor can see the truth")
