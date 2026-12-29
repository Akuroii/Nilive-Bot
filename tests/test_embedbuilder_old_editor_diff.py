"""The old editor's save contract, against fixtures captured from `main`.

`POST /api/embedbuilder/template/save` is shared. The rule this file pins:

  * a request **without** the new editor's marker stores exactly what `main`
    stored for the same body — compared as the stored JSON *text*, not as a
    parsed dict, because key order and key presence must not drift either;
  * a request **with** the marker still goes through the server's
    normalisation (ids, row indices, limits, trimming), and only adds back
    keys the replaced row already had.

The fixture is `tests/fixtures/embedbuilder_rows_from_main.json`, produced by
`scripts/capture_embedbuilder_rows.py` run inside a worktree of `main`
(`3426c8fa2c76b075e86a48455ae0651514666a05`). Nothing here is hand-written:
if a body's stored text differs from `main`'s, this test fails and says how.

Second half of the story, at the bottom: a row the new editor saved is loaded
the way the old page loads it and sent, with Discord mocked at the `_req`
boundary. If the two editors ever disagree about a stored row, the send is
where an owner would feel it.
"""
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ.setdefault("OWNER_ID", "999999999")
os.environ["DISCORD_TOKEN"] = "test-token-not-real"

from scripts.phase1_support import GUILD, USER, reset_database, rows, execute  # noqa: E402
import dashboard.app as dash  # noqa: E402
import dashboard.api.embedbuilder as eb_module  # noqa: E402

FIXTURES = json.loads((ROOT / "tests" / "fixtures" / "embedbuilder_rows_from_main.json")
                      .read_text(encoding="utf-8"))
BODIES = {key: value for key, value in FIXTURES.items() if not key.startswith("_")}

NEW_EDITOR = {"X-Nero-Editor": "1"}


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        self.guild_id = GUILD
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
                "VALUES (?, ?, 'owner', 1)", (GUILD, USER))
        dash.app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)
        self.client = dash.app.test_client()
        with self.client.session_transaction() as session:
            session.update(
                user={"id": str(USER), "username": "DiffOwner"},
                guild_id=GUILD,
                expires_at=time.time() + 7200,
                csrf_token="diff-csrf",
            )

    def save(self, body, new_editor=False):
        headers = {"X-CSRF-Token": "diff-csrf"}
        if new_editor:
            headers.update(NEW_EDITOR)
        return self.client.post("/api/embedbuilder/template/save", json=body, headers=headers)

    def stored_text(self, name):
        found = rows("SELECT data FROM embed_templates WHERE name = ?", (name,))
        return found[0][0] if found else None


class OldEditorBodiesMatchMain(_Base):
    """One test per body shape, so a failure names the shape."""

    async def _compare(self, key):
        entry = BODIES[key]
        response = self.save(entry["body"])
        self.assertEqual(response.status_code, entry["status"], key)
        self.assertEqual(response.get_json(), entry["response"], key)
        if entry["stored"] is None:
            self.assertIsNone(self.stored_text(entry["name"]), key)
            return
        stored = self.stored_text(entry["name"])
        self.assertIsNotNone(stored, key)
        # Text, not a dict: key order and key presence are part of the contract.
        self.assertEqual(stored, entry["stored"], key)
        self.assertEqual(json.loads(stored), json.loads(entry["stored"]), key)

    async def test_plain(self):
        await self._compare("plain")

    async def test_buttons(self):
        await self._compare("buttons")

    async def test_role_selects(self):
        await self._compare("role_selects")

    async def test_action_menus(self):
        await self._compare("action_menus")

    async def test_flat_row(self):
        await self._compare("flat_row")

    async def test_foreign_keys(self):
        await self._compare("foreign_keys")

    async def test_every_body_is_covered(self):
        tested = {"plain", "buttons", "role_selects", "action_menus", "flat_row", "foreign_keys"}
        self.assertEqual(tested, set(BODIES), "a body in the fixture has no test")


class TheNewEditorIsTheOnlyDifference(_Base):
    """The same bodies with the marker: normalised, nothing new gets in."""

    async def test_the_marker_is_what_changes_the_row(self):
        body = BODIES["foreign_keys"]["body"]
        self.save(body)
        without = json.loads(self.stored_text(BODIES["foreign_keys"]["name"]))

        # Same body, but a row that does not exist yet: both contracts agree,
        # which is what makes "preserve" about the stored row and not the call.
        self.save(dict(body, name="Foreign Keys Copy"), new_editor=True)
        with_marker = json.loads(self.stored_text("foreign keys copy"))

        self.assertEqual(without, with_marker,
                         "a first save has no row to preserve from, so both contracts agree")

    async def test_action_menu_values_are_normalised_with_the_marker_too(self):
        self.save(BODIES["action_menus"]["body"], new_editor=True)
        stored = json.loads(self.stored_text(BODIES["action_menus"]["name"]))
        menu = stored["action_select_menus"][0]
        self.assertEqual(menu["placeholder"], "What next?", "trimmed")
        self.assertEqual(menu["min_values"], 1)
        self.assertEqual(menu["max_values"], 1, "the server owns the limits")
        self.assertEqual(menu["row_index"], 1, "rows follow the buttons above it")
        self.assertEqual(menu["options"][0]["value"], "help")
        self.assertEqual(menu["options"][0]["label"], "Help")
        self.assertNotIn("keep_me", menu, "the request cannot inject a field")
        self.assertNotIn("emoji", menu["options"][0], "an empty emoji is not a stored field")

    async def test_a_request_never_overwrites_a_preserved_value(self):
        body = dict(BODIES["foreign_keys"]["body"])
        self.save(body, new_editor=True)
        first = json.loads(self.stored_text(BODIES["foreign_keys"]["name"]))
        tampered = dict(body, row_owner_note="from the request")
        self.save(tampered, new_editor=True)
        second = json.loads(self.stored_text(BODIES["foreign_keys"]["name"]))
        # Nothing to preserve on the first save, so nothing appears later.
        self.assertNotIn("row_owner_note", first)
        self.assertNotIn("row_owner_note", second)
        self.assertNotIn("guild_id", second)


# ── A row written by the new editor, read and sent by the old one ───────────

CHANNEL = "100"


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = {}

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload)


class _Req:
    class _Exceptions:
        RequestException = Exception

    exceptions = _Exceptions()

    def __init__(self, calls, channel=CHANNEL):
        self.calls = calls
        self.channel = channel

    def get(self, url, headers=None, timeout=None, **kwargs):
        self.calls.append(("GET", url, None))
        if url.endswith(f"/channels/{self.channel}"):
            return _Resp(200, {"id": self.channel, "name": "general", "type": 0,
                               "guild_id": str(GUILD)})
        return _Resp(404, {})

    def post(self, url, headers=None, json=None, data=None, timeout=None, **kwargs):
        self.calls.append(("POST", url, json))
        return _Resp(200, {"id": "999000111", "channel_id": self.channel})

    def patch(self, url, headers=None, json=None, timeout=None, **kwargs):
        self.calls.append(("PATCH", url, json))
        return _Resp(200, {"id": "999000111"})

    def delete(self, url, headers=None, timeout=None, **kwargs):
        self.calls.append(("DELETE", url, None))
        return _Resp(200, {})


class NewEditorRowSendsThroughTheOldEditor(_Base):
    """Save with the new editor, load and send the way the old page does."""

    async def test_a_row_saved_with_the_marker_round_trips_and_sends(self):
        body = {
            "name": "Send Probe",
            "content": "Pick a role",
            "embeds": [{"title": "Roles", "description": "Choose below",
                        "color": 0x7C5CBF}],
            "buttons": [],
            "select_menus": [],
            "action_select_menus": [{
                "id": "act_next",
                "placeholder": "What next?",
                "min_values": 1,
                "max_values": 1,
                "row_index": 0,
                "options": [{"value": "help", "label": "Help", "action_set_id": "set_help"}],
            }],
            "action_sets": [{
                "id": "set_help", "name": "Help",
                "actions": [{"type": "send_message", "message": "Here to help.", "public": True}],
            }],
            "panel_config": {},
        }
        from utils.action_menus import create_action_set

        # The guild Action Set the template references has to exist before the
        # old page can send it (that is what its own pre-flight check says).
        action_set, err = await create_action_set(GUILD, {
            "name": "Help",
            "actions": [{"type": "send_message", "message": "Here to help.", "public": True}],
        })
        self.assertIsNotNone(action_set, err)
        body["action_select_menus"][0]["options"][0]["action_set_id"] = action_set["id"]
        body["action_sets"][0]["id"] = action_set["id"]

        saved = self.save(body, new_editor=True)
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))

        # 1. Load it the way the old page does.
        loaded = self.client.get("/api/embedbuilder/template/send probe",
                                 headers={"X-CSRF-Token": "diff-csrf"}).get_json()
        template = loaded["template"]
        self.assertEqual(loaded["legacy_shape"], "wrapped")
        self.assertEqual(loaded["raw"], template)
        self.assertEqual(template["action_select_menus"][0]["options"][0]["action_set_id"],
                         action_set["id"])

        # 2. Build the payload exactly as `embedbuilder.html` builds it on Send.
        payload = {
            "content": template.get("content") or "",
            "embeds": template.get("embeds") or [],
            "buttons": template.get("buttons") or [],
            "select_menus": template.get("select_menus") or [],
            "action_select_menus": template.get("action_select_menus") or [],
            "panel_config": template.get("panel_config") or {},
            "nonce": "n-diff-probe",
        }
        calls = []
        reqs = _Req(calls, channel=CHANNEL)
        with patch.object(eb_module, "_req", reqs):
            response = self.client.post(
                "/api/embedbuilder/send",
                data={"channel_id": CHANNEL, "payload_json": json.dumps(payload)},
                headers={"X-CSRF-Token": "diff-csrf"})

        body_json = response.get_json()
        self.assertTrue(body_json.get("success"), body_json)

        posted = [entry for entry in calls if entry[0] == "POST"]
        self.assertTrue(posted, calls)
        sent = posted[-1][2]
        self.assertEqual(sent["content"], "Pick a role")
        self.assertEqual(sent["embeds"], template["embeds"])
        self.assertTrue(sent.get("nonce"), "the old page's nonce survives")
        components = sent.get("components") or []
        self.assertTrue(components, "the action menu became a component row")
        self.assertEqual(components[0]["type"], 1, "one action row")
        select = components[0]["components"][0]
        self.assertEqual(select["type"], 3, "the saved menu is a string select")
        self.assertTrue(select["custom_id"].startswith("act_sel_draft_"), select["custom_id"])
        self.assertEqual(select["placeholder"], "What next?")
        self.assertEqual(select["options"], [{"label": "Help", "value": "help"}])


if __name__ == "__main__":
    unittest.main()
