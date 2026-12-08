#!/usr/bin/env python3
"""
The publication-list read the Shop Designer runs every time the editor opens.

GET /api/shop-publisher/designs/<design_id>/publications is the exact route
behind the reported regression ("Waiting for this design's publication list to
load." with Publish permanently disabled). The route itself must stay a plain,
guild-scoped, read-only read whose SUCCESS envelope is what the frontend's
list state machine keys on:

  1. an existing saved design with NO publications answers 200 with
     success=true and publications=[] — an empty list is a LOADED list, never
     an error and never a hang;
  2. an existing saved design with publications returns its rows (exact
     channel_id_text for the duplicate guard, status, message_id, design_id);
  3. an unknown design is a 404 with success=false — a failure the client can
     surface as a recoverable error with a retry path;
  4. guild scoping is authoritative: another guild's design id 404s and
     another guild's publication rows never leak into this guild's list;
  5. the route is READ-ONLY (no row writes, no audit log) and owner-gated
     exactly like its neighbouring publisher routes.

Run:  python3 scripts/test_shop_publications_list_api.py
"""

import asyncio
import json
import time
import unittest

from phase1_support import (
    GUILD, USER, execute, rows, reset_database,
)
import dashboard.app as dashboard

app = dashboard.app
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)

DESIGN_JSON = json.dumps({
    "presentation": {"mode": "frame", "content": "Colour shop", "embeds": []},
    "products": [500],
    "action": {"kind": "option_select",
               "entries": [{"product_id": 600, "label": "Colour 01", "menu_index": 0}],
               "menus": [{"placeholder": "Choose a colour", "option_of_id": 500}]},
})

# A realistic 19-digit Discord snowflake: beyond 2^53, so it can only travel
# back to the browser as the exact decimal string (channel_id_text).
SNOWFLAKE = "1088248319982006322"


class PublicationsListApiTests(unittest.TestCase):
    def setUp(self):
        asyncio.run(reset_database())
        execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": USER, "username": "Reopen", "avatar": None},
                           guild_id=GUILD, expires_at=time.time() + 7200,
                           csrf_token="list-csrf")
        # The existing saved design the editor reopens.
        self.design_id = execute(
            "INSERT INTO shop_designs (guild_id, name, design_json) VALUES (?,?,?)",
            (GUILD, "Twenty colours", DESIGN_JSON))

    def get(self, design_id=None):
        return self.client.get(
            "/api/shop-publisher/designs/%s/publications"
            % (self.design_id if design_id is None else design_id))

    def seed_publication(self, guild_id, design_id, channel, message_id=None,
                         status="published"):
        return execute(
            "INSERT INTO shop_publications "
            "(guild_id, design_id, channel_id, message_id, status) "
            "VALUES (?,?,?,?,?)",
            (guild_id, design_id, int(channel), message_id, status))

    # 1 — no previous publications: an empty list is a successful, complete
    # answer. This is the response that must transition the UI to LOADED.
    def test_existing_design_with_no_publications_is_a_loaded_empty_list(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertIs(body["success"], True)
        self.assertEqual(body["publications"], [],
                         "an existing design with no publications answers success + []")
        self.assertEqual(set(body.keys()), {"success", "publications"},
                         "the envelope the frontend list state machine keys on")

    # 2 — one or more publications: rows arrive with the exact fields the
    # duplicate guard and the row actions consume.
    def test_existing_design_with_publications_returns_its_exact_rows(self):
        self.seed_publication(GUILD, self.design_id, SNOWFLAKE, 555001, "published")
        self.seed_publication(GUILD, self.design_id, "777000111", None, "failed")
        response = self.get()
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertIs(body["success"], True)
        self.assertEqual(len(body["publications"]), 2)
        by_channel = {row["channel_id_text"]: row for row in body["publications"]}
        published = by_channel[SNOWFLAKE]
        self.assertEqual(published["channel_id_text"], SNOWFLAKE,
                         "the exact decimal string must survive serialization")
        self.assertEqual(published["status"], "published")
        self.assertEqual(published["message_id"], 555001)
        self.assertEqual(published["design_id"], self.design_id)
        failed = by_channel["777000111"]
        self.assertEqual(failed["status"], "failed")
        self.assertIsNone(failed["message_id"])

    # 3 — an unknown design is a clean 404 the client renders as a
    # recoverable failure (with a retry), never a hang.
    def test_unknown_design_is_a_404_failure_not_a_hang(self):
        response = self.get(design_id=999999)
        self.assertEqual(response.status_code, 404)
        body = response.get_json()
        self.assertIs(body["success"], False)
        self.assertIn("error", body)

    # 4 — guild scoping: the design id must resolve in THIS guild and rows of
    # another guild must never appear in this guild's list.
    def test_guild_scoping_is_authoritative(self):
        other_guild = GUILD + 1
        execute("INSERT INTO shop_designs (guild_id, name, design_json) "
                "VALUES (?,?,?)", (other_guild, "Elsewhere", DESIGN_JSON))
        elsewhere_id = rows("SELECT id FROM shop_designs WHERE guild_id=?",
                            (other_guild,))[0][0]
        # Another guild's design id is not found from this session…
        self.assertEqual(self.get(design_id=elsewhere_id).status_code, 404)
        # …and another guild's publication row for OUR design id never leaks.
        self.seed_publication(other_guild, self.design_id, SNOWFLAKE, 424242)
        body = self.get().get_json()
        self.assertEqual(body["publications"], [],
                         "cross-guild publication rows stay invisible")

    # 5 — the read is side-effect free and owner-gated like every
    # neighbouring shop-publisher route.
    def test_route_is_read_only_and_owner_gated(self):
        self.seed_publication(GUILD, self.design_id, SNOWFLAKE, 555001)
        designs_before = rows("SELECT * FROM shop_designs ORDER BY id")
        publications_before = rows("SELECT * FROM shop_publications ORDER BY id")
        audit_before = rows("SELECT * FROM audit_log")
        for _ in range(2):
            self.assertEqual(self.get().status_code, 200)
        self.assertEqual(rows("SELECT * FROM shop_designs ORDER BY id"),
                         designs_before, "the read must not touch saved designs")
        self.assertEqual(rows("SELECT * FROM shop_publications ORDER BY id"),
                         publications_before, "the read must not touch publications")
        self.assertEqual(rows("SELECT * FROM audit_log"), audit_before,
                         "reading a list is not an auditable action")

        execute("UPDATE dashboard_users SET permission_level='admin'")
        self.assertEqual(self.get().status_code, 403,
                         "below owner, the list route refuses like its neighbours")
        execute("UPDATE dashboard_users SET permission_level='moderator'")
        self.assertEqual(self.get().status_code, 403)
        execute("DELETE FROM dashboard_users")
        self.assertEqual(self.get().status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
