#!/usr/bin/env python3
"""DRAFT SAVE — full draft-cycle integration tests (REVIEW/DRAFT_SAVE_DESIGN.md).

Real Flask + real SQLite (phase1_support scratch DB); only the Discord HTTP
boundary is faked (a FakeREST injected at dashboard.api.shop_publications
.DiscordREST, exactly where the production route constructs it). No mock ever
auto-succeeds a save or a validation step.

The cycle demanded by the approval (D-C):
  save an incomplete draft -> reload it -> complete it -> preview it ->
  publish it after the conditions are met, and prove an incomplete design can
NEVER reach Discord.

Run:  ~/.cache/nilive-test-env/bin/python scripts/test_shop_designer_draft_cycle.py
"""

import asyncio
import json
import time
import unittest
from unittest import mock

from phase1_support import GUILD, USER, execute, rows, reset_database
import dashboard.app as dashboard
from dashboard.api import shop_publications as pub_api

app = dashboard.app
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)


def seed_product(name="Cycle Role", kind="role", price=100, **over):
    columns = {
        "description": "Cycle item.", "price_diamonds": None, "role_id": 99,
        "duration_hours": None, "max_stock": None, "current_stock": None,
        "required_level": 0, "rarity": None, "icon_url": None,
        "prestige_tier": None, "enabled": 1, "featured": 0,
        "xp_boost_multiplier": None,
    }
    columns.update(over)
    return execute(
        "INSERT INTO shop_items (guild_id, name, type, price, description, "
        "price_diamonds, role_id, duration_hours, max_stock, current_stock, "
        "required_level, rarity, icon_url, prestige_tier, enabled, featured, "
        "xp_boost_multiplier) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (GUILD, name, kind, price, columns["description"],
         columns["price_diamonds"], columns["role_id"], columns["duration_hours"],
         columns["max_stock"], columns["current_stock"], columns["required_level"],
         columns["rarity"], columns["icon_url"], columns["prestige_tier"],
         columns["enabled"], columns["featured"], columns["xp_boost_multiplier"]))


class FakeREST:
    """The ONLY faked boundary: Discord HTTP. Records every attempted send so
    tests can prove nothing reaches Discord for an invalid design."""
    instances = []

    def __init__(self):
        self.created = []
        FakeREST.instances.append(self)

    def validate_channel_and_permissions(self, *args):
        return True

    def create_message(self, channel, payload):
        self.created.append((channel, payload))
        return 987654

    @classmethod
    def sent(cls):
        return [msg for inst in cls.instances for msg in inst.created]


class DraftCycleTests(unittest.TestCase):
    def setUp(self):
        asyncio.run(reset_database())
        FakeREST.instances = []
        execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": USER, "username": "Cycle", "avatar": None},
                           guild_id=GUILD, expires_at=time.time() + 7200,
                           csrf_token="cycle-csrf")

    # ── helpers ──────────────────────────────────────────────────────
    def save(self, payload, csrf=True):
        headers = {"X-CSRF-Token": "cycle-csrf"} if csrf else {}
        return self.client.post("/api/shop-publisher/designs",
                                json=payload, headers=headers)

    def list_designs(self):
        return self.client.get("/api/shop-publisher/designs")

    def preview(self, design):
        return self.client.post("/api/shop-publisher/preview",
                                json={"presentation": design["presentation"],
                                      "products": design["products"],
                                      "action": design["action"]},
                                headers={"X-CSRF-Token": "cycle-csrf"})

    def publish(self, design_id, channel_id=20, warning_token=None):
        body = {"design_id": design_id, "channel_id": channel_id}
        if warning_token is not None:
            body["warning_token"] = warning_token
        return self.client.post("/api/shop-publisher/publications/publish",
                                json=body, headers={"X-CSRF-Token": "cycle-csrf"})

    def publish_acknowledging_warnings(self, design_id):
        """The REAL two-phase publish: warnings (e.g. an unresolved
        {{product.token}} at message level) demand an explicit ack with the
        server-issued warning_token before anything is sent."""
        response = self.publish(design_id)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertTrue(body.get("requires_warning_ack"))
        return self.publish(design_id, warning_token=body["warning_token"])

    @staticmethod
    def draft(products, entries, presentation=None, action_kind="buttons", menus=None):
        action = {"kind": action_kind, "entries": entries}
        if menus is not None:
            action["menus"] = menus
        return {
            "presentation": presentation or {"mode": "per_product",
                                             "content": "Buy {{product.name}}!",
                                             "embeds": []},
            "products": products,
            "action": action,
        }

    # ── the demanded cycle ───────────────────────────────────────────
    def test_full_cycle_incomplete_save_reload_complete_preview_publish(self):
        role = seed_product("Cycle Role", "role", 100)
        color = seed_product("Cycle Color", "color", 50)

        # 1. SAVE an incomplete draft (roster present, no action entries yet).
        response = self.save({"name": "Cycle", "design": self.draft([role, color], [])})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertTrue(body["success"])
        self.assertIn("action_entry_count",
                      [p["code"] for p in body["draft_problems"]])
        design_id = body["design"]["id"]

        # 2. RELOAD it — the stored config round-trips and readiness is derived
        #    from the CURRENT catalog (D-B), still not publish-ready.
        listed = self.list_designs().get_json()["designs"]
        record = next(r for r in listed if r["id"] == design_id)
        self.assertEqual(record["design"]["products"], [role, color])
        self.assertIn("action_entry_count",
                      [p["code"] for p in record["draft_problems"]])

        # 3. COMPLETE it (both products get their button).
        complete = self.draft([role, color],
                              [{"product_id": role, "label": "Buy role"},
                               {"product_id": color, "label": "Buy color"}])
        response = self.save({"id": design_id, "name": "Cycle", "design": complete})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["draft_problems"], [])

        # 4. PREVIEW it through the real pipeline.
        response = self.preview(complete)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        action = response.get_json()["preview"]["action"]
        self.assertEqual(action["kind"], "buttons")
        self.assertEqual([e["custom_id"] for e in action["entries"]],
                         [f"shop_buy_{role}", f"shop_buy_{color}"])

        # 5. PUBLISH it — only now does anything reach the fake Discord
        #    (through the real warning-ack round trip).
        with mock.patch.object(pub_api, "DiscordREST", FakeREST):
            response = self.publish_acknowledging_warnings(design_id)
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        self.assertTrue(response.get_json()["success"])
        self.assertEqual(response.get_json()["publication"]["message_id"], 987654)
        self.assertEqual(len(FakeREST.sent()), 1)

    def test_presentation_only_draft_saves_and_cannot_publish(self):
        # D-A: Presentation-first sketch (no products, no entries) persists.
        role = seed_product()
        response = self.save({"name": "Sketch", "design": self.draft(
            [], [], presentation={"mode": "per_product", "content": "Later.", "embeds": []})})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        codes = [p["code"] for p in response.get_json()["draft_problems"]]
        self.assertIn("empty_roster", codes)
        self.assertIn("action_entry_count", codes)
        design_id = response.get_json()["design"]["id"]

        # It can NEVER reach Discord in this state.
        with mock.patch.object(pub_api, "DiscordREST", FakeREST):
            response = self.publish(design_id)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["code"], "publication_validation_failed")
        self.assertIn("empty_roster", [p["code"] for p in body["problems"]])
        self.assertEqual(FakeREST.sent(), [],
                         "an incomplete design must never reach Discord")

    def test_two_select_menus_unfinished_then_complete_then_publish(self):
        color_root = seed_product("Color Root", "color", 10)
        item_root = seed_product("Item Root", "role", 20)

        # Unfinished: menu 2 has zero choices.
        menus = [{"placeholder": "Choose a Color"}, {"placeholder": "Choose an Item"}]
        entries = [{"product_id": color_root, "label": "Color",
                    "description": "", "emoji": "", "menu_index": 0}]
        response = self.save({"name": "Menus", "design": self.draft(
            [color_root, item_root], entries,
            action_kind="product_select", menus=menus)})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertIn("action_menu_entry_count",
                      [p["code"] for p in response.get_json()["draft_problems"]])
        design_id = response.get_json()["design"]["id"]

        with mock.patch.object(pub_api, "DiscordREST", FakeREST):
            response = self.publish(design_id)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(FakeREST.sent(), [],
                         "an unfinished menu must never reach Discord")

        # Complete menu 2.
        entries.append({"product_id": item_root, "label": "Item",
                        "description": "", "emoji": "", "menu_index": 1})
        response = self.save({"id": design_id, "name": "Menus", "design": self.draft(
            [color_root, item_root], entries,
            action_kind="product_select", menus=menus)})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["draft_problems"], [])

        response = self.preview(self.draft([color_root, item_root], entries,
                                           action_kind="product_select", menus=menus))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        menu_ids = [m["component_custom_id"]
                    for m in response.get_json()["preview"]["action"]["menus"]]
        self.assertEqual(menu_ids, ["shop_buy_sel_0_0", "shop_buy_sel_0_1"])

        with mock.patch.object(pub_api, "DiscordREST", FakeREST):
            response = self.publish_acknowledging_warnings(design_id)
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        self.assertEqual(len(FakeREST.sent()), 1)

    # ── protections never weaken ─────────────────────────────────────
    def test_integrity_checks_still_reject_at_save(self):
        role = seed_product()
        response = self.save({"name": "Bad", "design": self.draft([role, 999], [])})
        self.assertEqual(response.status_code, 400)
        self.assertIn("unknown_product",
                      [p["code"] for p in response.get_json()["problems"]])

        other = seed_product("Other", "role", 5)
        response = self.save({"name": "Bad", "design": self.draft(
            [other], [{"product_id": role}])})
        self.assertEqual(response.status_code, 400)
        self.assertIn("entry_not_in_roster",
                      [p["code"] for p in response.get_json()["problems"]])
        self.assertEqual(rows("SELECT COUNT(*) FROM shop_designs"), [(0,)])

    def test_catalog_changes_reflected_in_derived_draft_problems(self):
        role = seed_product()
        complete = self.draft([role], [{"product_id": role, "label": "Buy"}])
        response = self.save({"name": "Live", "design": complete})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["draft_problems"], [])
        design_id = response.get_json()["design"]["id"]

        # The catalog changes under the saved design (D-B condition).
        execute("DELETE FROM shop_items WHERE id = ?", (role,))
        listed = self.list_designs().get_json()["designs"]
        record = next(r for r in listed if r["id"] == design_id)
        self.assertIn("unknown_product",
                      [p["code"] for p in record["draft_problems"]],
                      "read-time readiness must reflect the current catalog")

        with mock.patch.object(pub_api, "DiscordREST", FakeREST):
            response = self.publish(design_id)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(FakeREST.sent(), [])

    def test_protections_unchanged(self):
        role = seed_product()
        response = self.save({"name": "No CSRF",
                              "design": self.draft([role], [{"product_id": role}])},
                             csrf=False)
        self.assertEqual(response.status_code, 403)

        response = self.save({"id": 999999, "name": "Ghost",
                              "design": self.draft([role], [{"product_id": role}])})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["problems"][0]["code"], "unknown_design")

        anon = app.test_client()
        self.assertEqual(anon.get("/api/shop-publisher/designs").status_code, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
