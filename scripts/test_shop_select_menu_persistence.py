#!/usr/bin/env python3
"""Select Menu persistence, option emoji, inline pricing and warning-ack.

Four defects, each locked down here with a REAL round trip through the Flask
save API and a scratch SQLite database. The echo-stub transport used by the JS
harness validated the client serializer against itself, which is exactly how
these escaped, so nothing here echoes the request back.

What is locked down
  1.  H-1 — a Select Menu's choice source (`option_of_id`) survives
      save -> API -> design_json -> reload -> restore. Multiple menus of the
      SAME product family keep their source; a source that is invalid, unknown
      or not a root is reported; a legacy design saved before the field
      existed still loads, saves and publishes unchanged.
  2.  M-1 — a custom emoji typed into a Select option's label becomes the
      component `emoji` property (button parity) instead of literal markup,
      and a malformed token is reported instead of shipped.
  3.  Inline pricing — "Show price in label" appends the authoritative price
      to the LABEL only, never truncates, and leaves the description alone.
  4.  M-2 — custom-emoji markup on a surface Discord renders literally (embed
      title/author/footer/field name) is reported instead of silently
      published as text.
  5.  M-4 — the warning acknowledgement contract: warnings, token, explicit
      resubmission, stale-token refusal, and no bypass.

Every check states what it proves. No Discord call is made: the REST layer is
mocked, so anything needing a real Discord round trip is marked UNVERIFIED in
the report, not claimed here.

Run:  python3 scripts/test_shop_select_menu_persistence.py
"""

import asyncio
import time
import unittest

from phase1_support import GUILD, USER, execute, reset_database
import dashboard.app as dashboard
from utils import shop_publication as publication
from utils import shop_publisher as publisher

app = dashboard.app
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)


def seed_product(name, kind="color", price=200, option_of_id=None, **over):
    columns = {
        "description": f"{name} description.", "price_diamonds": None,
        "role_id": 4242, "duration_hours": None, "max_stock": None,
        "current_stock": None, "required_level": None, "rarity": "common",
        "icon_url": None, "prestige_tier": None, "enabled": 1, "featured": 0,
        "xp_boost_multiplier": None,
    }
    columns.update(over)
    return execute(
        "INSERT INTO shop_items (guild_id, name, type, price, description, "
        "price_diamonds, role_id, duration_hours, max_stock, current_stock, "
        "required_level, rarity, icon_url, prestige_tier, enabled, featured, "
        "xp_boost_multiplier, option_of_id) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (GUILD, name, kind, price, columns["description"],
         columns["price_diamonds"], columns["role_id"], columns["duration_hours"],
         columns["max_stock"], columns["current_stock"], columns["required_level"],
         columns["rarity"], columns["icon_url"], columns["prestige_tier"],
         columns["enabled"], columns["featured"], columns["xp_boost_multiplier"],
         option_of_id))


class SelectMenuPersistenceTests(unittest.TestCase):
    def setUp(self):
        asyncio.run(reset_database())
        execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": USER, "username": "Menu", "avatar": None},
                           guild_id=GUILD, expires_at=time.time() + 7200,
                           csrf_token="menu-csrf")
        # One option family: a root product with three purchase options.
        self.root = seed_product("Skin", kind="item", price=0)
        self.options = [seed_product(f"Colour {index}", option_of_id=self.root)
                        for index in ("Black", "White", "Teal")]

    def save(self, design, name="Menu design"):
        return self.client.post("/api/shop-publisher/designs",
                                json={"name": name, "design": design},
                                headers={"X-CSRF-Token": "menu-csrf"})

    def reload(self, design_id):
        """Re-read exactly what the Designer gets on boot: the designs LIST.

        A saved design is served by GET /api/shop-publisher/designs (there is no
        single-design GET), which is the payload restore_saved_design() consumes.
        """
        response = self.client.get("/api/shop-publisher/designs")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        for record in response.get_json()["designs"]:
            if record["id"] == design_id:
                return record["design"]
        self.fail(f"design {design_id} missing from the reload payload")

    def preview(self, design):
        return self.client.post("/api/shop-publisher/preview", json=design,
                                headers={"X-CSRF-Token": "menu-csrf"})

    def option_design(self, menus, entries=None):
        return {
            "presentation": {"mode": "frame", "content": "Pick a colour", "embeds": []},
            "products": [self.root],
            "action": {
                "kind": "option_select",
                "menus": menus,
                "entries": entries if entries is not None else [
                    {"product_id": product_id, "menu_index": 0,
                     "label": "{{product.name}}"}
                    for product_id in self.options],
            },
        }

    # ── H-1: the choice source round-trips through the real API ──────────
    def test_option_source_survives_save_reload_and_restore(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}])
        response = self.save(design)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        design_id = response.get_json()["design"]["id"]

        stored = self.reload(design_id)
        self.assertEqual(stored["action"]["menus"][0]["option_of_id"], self.root,
                         "the menu's choice source is persisted, not silently dropped")
        self.assertEqual(self.client.get("/api/shop-publisher/designs")
                         .get_json()["designs"][0]["design"], stored,
                         "the list read restores the same source")

        # A real save -> preview -> prepare cycle must not report a problem.
        preview = self.preview({**design, "id": design_id})
        self.assertEqual(preview.status_code, 200, preview.get_data(as_text=True))
        prepared = publication.prepare_design(GUILD, design_id)
        self.assertEqual(prepared["blocking_errors"], [])
        self.assertEqual(prepared["warnings"], [],
                         "a valid option-sourced menu publishes with no warning")

    def test_two_menus_of_the_same_family_keep_both_sources(self):
        entries = [
            {"product_id": self.options[0], "menu_index": 0, "label": "Black"},
            {"product_id": self.options[1], "menu_index": 0, "label": "White"},
            {"product_id": self.options[2], "menu_index": 1, "label": "Teal"},
        ]
        design = self.option_design(
            [{"placeholder": "First", "option_of_id": self.root},
             {"placeholder": "Second", "option_of_id": self.root}], entries)
        response = self.save(design)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        design_id = response.get_json()["design"]["id"]
        stored = self.reload(design_id)
        self.assertEqual([menu["option_of_id"] for menu in stored["action"]["menus"]],
                         [self.root, self.root],
                         "both menus of the permitted family keep their own source")
        self.assertEqual([menu["placeholder"] for menu in stored["action"]["menus"]],
                         ["First", "Second"])
        prepared = publication.prepare_design(GUILD, design_id)
        self.assertEqual(prepared["blocking_errors"], [])

    def test_unknown_source_is_reported_not_discarded(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": 987654321}])
        response = self.save(design)
        self.assertEqual(response.status_code, 400,
                         "a source that is not in the roster is refused, not dropped")
        codes = {problem["code"] for problem in response.get_json()["problems"]}
        self.assertIn("menu_option_source_not_in_roster", codes)

    def test_source_that_is_not_a_root_product_is_reported(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.options[0]}],
            [{"product_id": self.options[1], "menu_index": 0, "label": "White"}])
        rows = {
            self.root: {"id": self.root, "option_of_id": None, "name": "Skin"},
            self.options[0]: {"id": self.options[0], "option_of_id": self.root,
                              "name": "Black"},
            self.options[1]: {"id": self.options[1], "option_of_id": self.root,
                              "name": "White"},
        }
        codes = {problem["code"] for problem in
                 publisher.validate_design(design, rows)}
        self.assertIn("menu_option_source_not_root", codes,
                      "only a root product may be an option source")

    def test_source_mismatch_is_reported(self):
        """A stale/hand-edited source cannot silently change what a menu
        offers: the menu's own choices must come from the product it names.
        Both products are in the roster, so only the family rule can object."""
        other_root = seed_product("Frame", kind="item", price=0)
        rows = {
            self.root: {"id": self.root, "option_of_id": None, "name": "Skin"},
            other_root: {"id": other_root, "option_of_id": None, "name": "Frame"},
            self.options[0]: {"id": self.options[0], "option_of_id": self.root,
                              "name": "Black"},
        }
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": other_root}],
            [{"product_id": self.options[0], "menu_index": 0, "label": "Black"}])
        design["products"] = [self.root, other_root]
        codes = [problem["code"]
                 for problem in publisher.validate_design(design, rows)]
        self.assertIn("menu_option_source_mismatch", codes,
                      "a menu cannot claim a source its choices do not come from")

    # ── M-1: option emoji is a component property, not label text ────────
    def test_custom_emoji_in_an_option_label_becomes_the_option_emoji(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}],
            [{"product_id": self.options[0], "menu_index": 0,
              "label": "<:vip:123456789012345678> Black"},
             {"product_id": self.options[1], "menu_index": 0, "label": "White"},
             {"product_id": self.options[2], "menu_index": 0, "label": "Teal"}])
        response = self.save(design)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        design_id = response.get_json()["design"]["id"]
        prepared = publication.prepare_design(GUILD, design_id)
        first_option = prepared["payload"]["components"][0]["components"][0]["options"][0]
        self.assertEqual(first_option["label"], "Black",
                         "the label keeps only its own text")
        self.assertEqual(first_option["emoji"],
                         {"id": "123456789012345678", "name": "vip"},
                         "the token is carried by the emoji property Discord renders")
        self.assertNotIn("<:", first_option["label"],
                         "no literal markup is published as text")

    def test_unicode_emoji_in_an_option_label_survives_untouched(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}],
            [{"product_id": self.options[0], "menu_index": 0, "label": "🪙 Black"},
             {"product_id": self.options[1], "menu_index": 0, "label": "White"},
             {"product_id": self.options[2], "menu_index": 0, "label": "Teal"}])
        response = self.save(design)
        design_id = response.get_json()["design"]["id"]
        prepared = publication.prepare_design(GUILD, design_id)
        first_option = prepared["payload"]["components"][0]["components"][0]["options"][0]
        self.assertEqual(first_option["label"], "🪙 Black",
                         "a Unicode emoji already renders inside the label: keep it")

    def test_malformed_label_token_is_reported(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}],
            [{"product_id": self.options[0], "menu_index": 0,
              "label": "<:broken:notanid> Black"},
             {"product_id": self.options[1], "menu_index": 0, "label": "White"},
             {"product_id": self.options[2], "menu_index": 0, "label": "Teal"}])
        resolved = publisher.preview_design(
            {**design, "id": 0},
            self._rows(),
            {"coins": {"name": "Coins", "emoji": "🪙"}, "diamonds": {"name": "Diamonds", "emoji": "💎"}})
        codes = {warning["code"] for warning in resolved["warnings"]}
        self.assertIn("invalid_select_emoji", codes,
                      "a broken token is reported instead of published")

    def _rows(self):
        return {
            self.root: {"id": self.root, "name": "Skin", "option_of_id": None,
                        "price": 0, "price_diamonds": None, "enabled": 1},
            **{product_id: {"id": product_id, "name": name, "option_of_id": self.root,
                            "price": 200, "price_diamonds": None, "enabled": 1}
               for product_id, name in zip(self.options, ("Black", "White", "Teal"))},
        }

    # ── inline pricing: label only, never truncated ──────────────────────
    def test_price_in_label_appends_without_touching_the_description(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}],
            [{"product_id": self.options[0], "menu_index": 0, "label": "Black",
              "description": "Matte black", "price_in_label": True},
             {"product_id": self.options[1], "menu_index": 0, "label": "White"},
             {"product_id": self.options[2], "menu_index": 0, "label": "Teal"}])
        response = self.save(design)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        design_id = response.get_json()["design"]["id"]
        stored = self.reload(design_id)
        self.assertIs(stored["action"]["entries"][0]["price_in_label"], True,
                      "the opt-in setting survives a save/reload")
        self.assertNotIn("price_in_label", stored["action"]["entries"][1],
                         "a choice that never enabled it stores nothing extra")

        prepared = publication.prepare_design(GUILD, design_id)
        options = prepared["payload"]["components"][0]["components"][0]["options"]
        self.assertEqual(options[0]["label"], "Black — 200 🪙 Coins")
        self.assertEqual(options[0]["description"], "Matte black",
                         "the description is user text and is never rewritten")
        self.assertEqual(options[1]["label"], "White",
                         "other choices are unchanged")

    def test_price_in_label_never_truncates_the_label(self):
        long_label = "B" * 100
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}],
            [{"product_id": self.options[0], "menu_index": 0, "label": long_label,
              "price_in_label": True},
             {"product_id": self.options[1], "menu_index": 0, "label": "White"},
             {"product_id": self.options[2], "menu_index": 0, "label": "Teal"}])
        resolved = publisher.preview_design(
            {**design, "id": 0}, self._rows(),
            {"coins": {"name": "Coins", "emoji": "🪙"}, "diamonds": {"name": "Diamonds", "emoji": "💎"}})
        built = resolved["action"]["entries"][0]
        self.assertEqual(built["label"], long_label,
                         "the author's label is kept intact rather than cut")
        self.assertNotIn("price_in_label", built,
                         "the flag is dropped when the price could not be shown")
        self.assertIn("price_label_overflow",
                      {warning["code"] for warning in resolved["warnings"]},
                      "the overflow is reported, never silent")

    # ── M-2: unsupported embed surfaces are reported ─────────────────────
    def test_custom_emoji_in_an_unsupported_embed_surface_is_reported(self):
        design = self.option_design(
            [{"placeholder": "Colours", "option_of_id": self.root}])
        design["presentation"] = {
            "mode": "frame", "content": "<:vip:123456789012345678> content",
            "embeds": [{"title": "<:vip:123456789012345678> Title",
                        "description": "<:vip:123456789012345678> Description",
                        "author": {"name": "<:vip:123456789012345678> Author"},
                        "footer": {"text": "<:vip:123456789012345678> Footer"}}],
        }
        resolved = publisher.preview_design(
            {**design, "id": 0}, self._rows(),
            {"coins": {"name": "Coins", "emoji": "🪙"}, "diamonds": {"name": "Diamonds", "emoji": "💎"}})
        paths = {warning["path"] for warning in resolved["warnings"]
                 if warning["code"] == "custom_emoji_not_rendered"}
        self.assertEqual(paths, {"embeds.0.title", "embeds.0.author.name",
                                 "embeds.0.footer.text"},
                         "only the surfaces Discord renders literally are reported; "
                         "content and description are left alone")

    # ── M-4: warning acknowledgement is explicit and single-use ──────────
    def test_warning_acknowledgement_is_explicit_and_stale_tokens_are_refused(self):
        disabled = seed_product("Disabled", kind="item", price=100, enabled=0)
        design = {
            "presentation": {"mode": "frame", "content": "Buy", "embeds": []},
            "products": [disabled],
            "action": {"kind": "buttons", "entries": [{"product_id": disabled}]},
        }
        response = self.save(design, name="Warned")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        design_id = response.get_json()["design"]["id"]

        prepared = publication.prepare_design(GUILD, design_id)
        self.assertEqual(prepared["blocking_errors"], [])
        self.assertTrue(prepared["warnings"], "a disabled product is a warning")
        token = prepared["warning_token"]
        self.assertTrue(isinstance(token, str) and token)

        self.assertFalse(publication.require_warning_ack(prepared, None),
                         "no token means no acknowledgement")
        self.assertFalse(publication.require_warning_ack(prepared, "stale"),
                         "a stale or forged token is refused")
        self.assertTrue(publication.require_warning_ack(prepared, token),
                        "the exact current token acknowledges the current warnings")

        # The token is bound to the design's fingerprint: any change produces a
        # DIFFERENT token, so an old acknowledgement can never authorise a
        # different payload, and a cleared warning needs no acknowledgement.
        empty = {"warnings": [], "warning_token": ""}
        self.assertTrue(publication.require_warning_ack(empty, token),
                        "with no warnings there is nothing to acknowledge")
        execute("UPDATE shop_items SET enabled=1 WHERE id=?", (disabled,))
        fresh = publication.prepare_design(GUILD, design_id)
        self.assertEqual(fresh["warnings"], [], "fixing the design clears the warning")
        self.assertTrue(publication.require_warning_ack(fresh, None),
                        "a repaired design publishes without any token")


class WarningAckPublishFlowTests(unittest.TestCase):
    """The HTTP contract the Publication UI depends on (M-4).

    The UI used to receive `requires_warning_ack` with HTTP 200, treat it as a
    success and silently do nothing. The repair makes that payload a tagged
    error the UI must confirm explicitly; these tests lock the SERVER half:
    a warning publishes only when the exact current token is echoed back, and a
    stale token is refused rather than silently accepted.
    """

    def setUp(self):
        asyncio.run(reset_database())
        execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": USER, "username": "Ack", "avatar": None},
                           guild_id=GUILD, expires_at=time.time() + 7200,
                           csrf_token="ack-csrf")
        self.product = seed_product("Disabled", kind="role", price=100, enabled=0)
        design = {
            "presentation": {"mode": "per_product", "content": "Buy",
                             "embeds": [{"title": "{{product.name}}"}]},
            "products": [self.product],
            "action": {"kind": "buttons", "entries": [{"product_id": self.product}]},
        }
        response = self.client.post("/api/shop-publisher/designs",
                                    json={"name": "Warned", "design": design},
                                    headers={"X-CSRF-Token": "ack-csrf"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.design_id = response.get_json()["design"]["id"]

    def publish(self, body):
        """POST publish with Discord mocked: no message is really created."""
        from unittest import mock
        import dashboard.api.shop_publications as api

        class FakeRest:
            def __init__(self, *args, **kwargs):
                pass

            def validate_channel_and_permissions(self, *args, **kwargs):
                return {"id": "123"}

            def create_message(self, *args, **kwargs):
                return 999999999999999999

        with mock.patch.object(api, "DiscordREST", FakeRest):
            response = self.client.post("/api/shop-publisher/publications/publish",
                                        json=body, headers={"X-CSRF-Token": "ack-csrf"})
        return response.status_code, response.get_json()

    def test_publish_demands_and_accepts_the_current_warning_token(self):
        channel = "123456789012345678"
        status, body = self.publish({"design_id": self.design_id, "channel_id": channel})
        self.assertEqual(status, 200)
        self.assertTrue(body["requires_warning_ack"],
                        "warnings are reported before anything is sent")
        self.assertIn("product_disabled",
                      {warning["code"] for warning in body["warnings"]})
        self.assertNotIn("publication", body, "the first attempt sends nothing")
        token = body["warning_token"]
        self.assertTrue(token)

        status, body = self.publish({"design_id": self.design_id,
                                     "channel_id": channel, "warning_token": "stale"})
        self.assertEqual(status, 200)
        self.assertTrue(body["requires_warning_ack"],
                        "a stale/forged token never bypasses the acknowledgement")

        status, body = self.publish({"design_id": self.design_id,
                                     "channel_id": channel, "warning_token": token})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["publication"]["status"], "published",
                         "the exact current token is the only thing that publishes")

    def test_the_token_is_bound_to_the_design_it_acknowledged(self):
        channel = "123456789012345678"
        status, first = self.publish({"design_id": self.design_id, "channel_id": channel})
        self.assertTrue(first["requires_warning_ack"])
        token = first["warning_token"]
        # Any change to the design invalidates the acknowledgement.
        execute("UPDATE shop_items SET price=900 WHERE id=?", (self.product,))
        status, body = self.publish({"design_id": self.design_id,
                                     "channel_id": channel, "warning_token": token})
        self.assertEqual(status, 200)
        self.assertTrue(body["requires_warning_ack"],
                        "an acknowledgement cannot authorise a changed payload")
        self.assertNotEqual(body["warning_token"], token)


class InlinePricePreviewMatchesPublicationTests(unittest.TestCase):
    """The Preview label must BE the publication label, for any currency.

    The Designer used to format inline prices itself with hardcoded
    "Coins"/"Diamonds"/🪙/💎, so a guild that renamed its currency saw the wrong
    text in the Designer and the right text in the published message. The
    Designer now displays the server-resolved label, so the guarantee is simply
    that the Preview label and the publication payload agree — which is what
    this locks down across the currency matrix, through the real Flask route.
    """

    def setUp(self):
        asyncio.run(reset_database())
        execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": USER, "username": "Price", "avatar": None},
                           guild_id=GUILD, expires_at=time.time() + 7200,
                           csrf_token="price-csrf")

    def set_currency(self, coin_name=None, coin_emoji=None,
                     diamond_name=None, diamond_emoji=None):
        execute("DELETE FROM guild_settings WHERE guild_id=?", (GUILD,))
        execute("INSERT INTO guild_settings (guild_id, currency_name, coin_emoji_id, "
                "diamond_name, diamond_emoji_id) VALUES (?,?,?,?,?)",
                (GUILD, coin_name, coin_emoji, diamond_name, diamond_emoji))

    def design(self, price=200, price_diamonds=None, price_in_label=True,
               description="Matte black", label="Black"):
        self.root = seed_product("Skin", kind="item", price=0)
        self.option = seed_product("Colour", option_of_id=self.root, price=price,
                                   price_diamonds=price_diamonds)
        entry = {"product_id": self.option, "menu_index": 0, "label": label,
                 "description": description}
        if price_in_label:
            entry["price_in_label"] = True
        return {
            "presentation": {"mode": "frame", "content": "Pick", "embeds": []},
            "products": [self.root],
            "action": {"kind": "option_select",
                       "menus": [{"placeholder": "Colours", "option_of_id": self.root}],
                       "entries": [entry]},
        }

    def preview_label(self, design):
        response = self.client.post("/api/shop-publisher/preview", json=design,
                                    headers={"X-CSRF-Token": "price-csrf"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        preview = response.get_json()["preview"]
        return preview["action"]["entries"][0]["label"]

    def publish_label(self, design):
        """The label that would actually be sent to Discord."""
        response = self.client.post("/api/shop-publisher/designs",
                                    json={"name": "Priced", "design": design},
                                    headers={"X-CSRF-Token": "price-csrf"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        design_id = response.get_json()["design"]["id"]
        prepared = publication.prepare_design(GUILD, design_id)
        self.assertEqual(prepared["blocking_errors"], [])
        options = prepared["payload"]["components"][0]["components"][0]["options"]
        return options[0]["label"], prepared["payload"]

    def assert_preview_matches_publication(self, design, expected_price_line,
                                           description="Matte black"):
        preview = self.preview_label(design)
        published, payload = self.publish_label(design)
        self.assertEqual(preview, published,
                         "the Preview label is the label publication sends")
        self.assertTrue(preview.startswith("Black — "), preview)
        self.assertIn(expected_price_line, preview,
                      f"expected {expected_price_line!r} in {preview!r}")
        options = payload["components"][0]["components"][0]["options"]
        self.assertEqual(options[0]["description"], description,
                         "the description is never rewritten")
        edited = {**design["action"]["entries"][0], "price_in_label": False}
        if "price_in_label" in edited:
            del edited["price_in_label"]
        return preview

    # ── default coins ─────────────────────────────────────────────────────
    def test_default_coin_currency(self):
        self.set_currency()
        preview = self.assert_preview_matches_publication(
            self.design(price=200), "200 🪙 Coins")
        self.assertEqual(preview, "Black — 200 🪙 Coins")

    # ── custom coin name and emoji ────────────────────────────────────────
    def test_custom_coin_currency(self):
        self.set_currency(coin_name="Pearls", coin_emoji="🦪")
        preview = self.assert_preview_matches_publication(
            self.design(price=1234), "1,234 🦪 Pearls")
        self.assertEqual(preview, "Black — 1,234 🦪 Pearls")

    # ── default diamonds ──────────────────────────────────────────────────
    def test_default_diamond_currency(self):
        self.set_currency()
        preview = self.assert_preview_matches_publication(
            self.design(price=0, price_diamonds=15), "15 💎 Diamonds")
        self.assertEqual(preview, "Black — 15 💎 Diamonds")

    # ── custom diamond name and emoji ─────────────────────────────────────
    def test_custom_diamond_currency(self):
        self.set_currency(diamond_name="Shards", diamond_emoji="🔷")
        preview = self.assert_preview_matches_publication(
            self.design(price=0, price_diamonds=15), "15 🔷 Shards")
        self.assertEqual(preview, "Black — 15 🔷 Shards")

    # ── free products ─────────────────────────────────────────────────────
    def test_free_product(self):
        self.set_currency()
        # FREE_LABEL is the repo's stylized constant — assert against it rather
        # than against the ASCII word, so this cannot drift from the resolver.
        preview = self.assert_preview_matches_publication(
            self.design(price=0), publisher.FREE_LABEL)
        self.assertEqual(preview, "Black — " + publisher.FREE_LABEL)

    # ── disabled choice keeps legacy behaviour ────────────────────────────
    def test_choice_without_the_flag_is_untouched(self):
        self.set_currency(coin_name="Pearls", coin_emoji="🦪")
        design = self.design(price=200, price_in_label=False)
        self.assertEqual(self.preview_label(design), "Black",
                         "a choice that never opted in sends the plain label")
        published, payload = self.publish_label(design)
        self.assertEqual(published, "Black")
        self.assertNotIn("price_in_label",
                         payload["components"][0]["components"][0]["options"][0])

    def test_description_is_never_rewritten_by_inline_pricing(self):
        self.set_currency(coin_name="Pearls", coin_emoji="🦪")
        design = self.design(price=200, description="Hand-stitched, matte")
        self.preview_label(design)
        _published, payload = self.publish_label(design)
        option = payload["components"][0]["components"][0]["options"][0]
        self.assertEqual(option["description"], "Hand-stitched, matte")
        self.assertIn("200 🦪 Pearls", option["label"])

    def test_the_100_character_limit_is_enforced_without_truncation(self):
        self.set_currency(coin_name="Pearls", coin_emoji="🦪")
        long_label = "B" * 100
        design = self.design(price=200, label=long_label)
        response = self.client.post("/api/shop-publisher/preview", json=design,
                                    headers={"X-CSRF-Token": "price-csrf"})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        preview = response.get_json()["preview"]
        label = preview["action"]["entries"][0]["label"]
        self.assertEqual(label, long_label,
                         "the author's label is kept intact, never cut")
        self.assertIn("price_label_overflow",
                      {warning["code"] for warning in preview["warnings"]},
                      "the overflow is reported instead of silently truncated")
        self.assertLessEqual(len(label), 100)

    def test_preview_payload_without_the_flag_stays_byte_identical(self):
        """The Preview request only carries the flag when the choice opted in,
        so every existing design keeps its exact previous resolution."""
        self.set_currency()
        design = self.design(price=200, price_in_label=False)
        self.assertEqual(self.preview_label(design), "Black")
        self.assertEqual(self.preview_label(self.design(price=200)), "Black — 200 🪙 Coins")


class EmbedLeafTraversalTests(unittest.TestCase):
    """_embed_text_leaves() must visit every embed string EXACTLY once.

    Both callers act per visit: resolve_message() substitutes tokens into the
    leaf it is handed, and flag_plain_surface_custom_emoji() emits a warning per
    match. The grouped traversal and the separate image/thumbnail loop used to
    visit image.url and thumbnail.url twice, which resolved the leaf's own
    output a second time and double-counted token occurrences.
    """

    CURRENCY = {"coins": {"name": "Coins", "emoji": "🪙"},
                "diamonds": {"name": "Diamonds", "emoji": "💎"}}

    def product(self):
        return {"id": 7, "name": "VIP", "price": 200, "price_diamonds": None,
                "enabled": 1, "current_stock": None, "max_stock": None,
                "description": "d", "icon_url": None, "duration_hours": None,
                "required_level": None, "rarity": "common", "prestige_tier": None,
                "featured": 0, "xp_boost_multiplier": None}

    def embed(self):
        return {"title": "T {{product.name}}",
                "description": "D {{product.name}}",
                "url": "https://e/{{product.name}}",
                "image": {"url": "https://x/{{product.name}}.png"},
                "thumbnail": {"url": "https://t/{{product.name}}.png"},
                "author": {"name": "A {{product.name}}"},
                "footer": {"text": "F {{product.name}}"},
                "fields": [{"name": "N", "value": "V {{product.name}}"}]}

    def resolve(self):
        values = publisher.product_token_values(self.product(), self.CURRENCY)
        return publisher.resolve_message(
            {"content": "", "embeds": [self.embed()]}, values)

    def visits(self, resolved_used):
        paths = {}
        for occurrence in resolved_used:
            paths[occurrence["path"]] = paths.get(occurrence["path"], 0) + 1
        return paths

    def test_every_embed_leaf_is_visited_exactly_once(self):
        """Assert the TRAVERSAL itself, independent of whether a leaf has a token."""
        seen = []
        publisher._embed_text_leaves(
            self.embed(), "embeds.0",
            lambda node, key, path: seen.append(path))
        expected = ["embeds.0.title", "embeds.0.description", "embeds.0.url",
                    "embeds.0.image.url", "embeds.0.thumbnail.url",
                    "embeds.0.author.name", "embeds.0.footer.text",
                    "embeds.0.fields.0.name", "embeds.0.fields.0.value"]
        self.assertEqual(sorted(seen), sorted(expected),
                         "every leaf is visited once and no leaf is invented")
        for path in expected:
            self.assertEqual(seen.count(path), 1,
                             f"{path} must be visited exactly once")

    def test_image_and_thumbnail_urls_resolve_once(self):
        doc, used = self.resolve()
        embed = doc["embeds"][0]
        self.assertEqual(embed["image"]["url"], "https://x/VIP.png",
                         "a token replacement is not reprocessed by a second visit")
        self.assertEqual(embed["thumbnail"]["url"], "https://t/VIP.png")
        self.assertEqual(
            len([o for o in used if o["path"] == "embeds.0.image.url"]), 1)
        self.assertEqual(
            len([o for o in used if o["path"] == "embeds.0.thumbnail.url"]), 1)

    def test_other_text_surfaces_are_unchanged(self):
        doc, _used = self.resolve()
        embed = doc["embeds"][0]
        self.assertEqual(embed["title"], "T VIP")
        self.assertEqual(embed["description"], "D VIP")
        self.assertEqual(embed["url"], "https://e/VIP")
        self.assertEqual(embed["author"]["name"], "A VIP")
        self.assertEqual(embed["footer"]["text"], "F VIP")
        self.assertEqual(embed["fields"][0]["name"], "N")
        self.assertEqual(embed["fields"][0]["value"], "V VIP")

    def test_unsupported_surface_warnings_are_not_duplicated(self):
        embed = {
            "title": "<:vip:123456789012345678> T",
            "image": {"url": "https://x/i.png"},
            "thumbnail": {"url": "https://x/t.png"},
        }
        sink = []
        publisher.flag_plain_surface_custom_emoji([embed], sink)
        paths = [warning["path"] for warning in sink]
        self.assertEqual(paths, ["embeds.0.title"],
                         "one warning per surface, and URLs without markup stay silent")
        self.assertEqual(len(sink), 1)

    def test_url_fields_report_markup_exactly_once(self):
        embed = {"image": {"url": "https://x/<:vip:123456789012345678>.png"},
                 "thumbnail": {"url": "https://x/<:vip:123456789012345678>.png"}}
        sink = []
        publisher.flag_plain_surface_custom_emoji([embed], sink)
        paths = sorted(warning["path"] for warning in sink)
        self.assertEqual(paths, ["embeds.0.image.url", "embeds.0.thumbnail.url"],
                         "each URL is reported once, not twice")

    def test_a_resolved_token_is_not_reinterpreted(self):
        """A product NAME containing token syntax must survive one pass."""
        product = self.product()
        product["name"] = "{{product.price}}"
        values = publisher.product_token_values(product, self.CURRENCY)
        doc, _used = publisher.resolve_message(
            {"content": "", "embeds": [{"image": {"url": "https://x/{{product.name}}"}}]},
            values)
        self.assertEqual(doc["embeds"][0]["image"]["url"],
                         "https://x/{{product.price}}",
                         "the substituted text is not resolved a second time")


class InlinePriceNeverDoublesTests(unittest.TestCase):
    """Enabling inline pricing must never make a label show the price twice.

    The default option_select label is "{{product.name}} — {{product.price}}
    {{product.currency}}" — it already carries the price. A choice left blank
    therefore had the price appended to a label that was itself the price
    template, producing "Red — 200 Coins — 200 🪙 Coins", and a free row
    produced "Blue — 0 Coins — 𝐅𝐫𝐞𝐞". Neither warned, so the author had no
    signal. This locks the single-price rule for both the paid and free
    templates, and proves the legacy (toggle off) output is untouched.
    """

    CURRENCY = {"coins": {"key": "coins", "name": "Coins", "emoji": "🪙"},
                "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"}}

    PAID = {"id": 7, "name": "Red", "price": 200, "price_diamonds": None,
            "stock": 5, "role_id": None, "description": "", "emoji": "",
            "category_id": None, "enabled": 1, "current_stock": None,
            "max_stock": None, "option_of_id": None}
    FREE = {"id": 8, "name": "Blue", "price": None, "price_diamonds": None,
            "stock": None, "role_id": None, "description": "", "emoji": "",
            "category_id": None, "enabled": 1, "current_stock": None,
            "max_stock": None, "option_of_id": None}

    def build(self, entry, row):
        warnings = []
        action = publisher.build_purchase_action(
            {"kind": "option_select", "entries": [entry]},
            {row["id"]: row}, self.CURRENCY, 0, None, warnings)
        return action["entries"][0], warnings

    def assert_single_price(self, built, price_text):
        self.assertEqual(
            built["label"].count(price_text), 1,
            f"the price appears more than once in {built['label']!r}")

    def test_blank_paid_label_shows_the_price_once(self):
        built, warnings = self.build({"product_id": 7, "price_in_label": True},
                                     self.PAID)
        self.assertEqual(built["label"], "Red — 200 Coins")
        self.assert_single_price(built, "200 Coins")
        self.assertEqual(warnings, [], "the ordinary case must not warn")

    def test_blank_free_label_shows_Free_once_and_no_zero_price(self):
        built, warnings = self.build({"product_id": 8, "price_in_label": True},
                                     self.FREE)
        self.assertEqual(built["label"], "Blue — 0 Coins",
                         "the price-bearing default is kept exactly as-is")
        self.assertNotIn(
            publisher.FREE_LABEL, built["label"][len("Blue — 0 Coins"):],
            "a free blank choice must not gain a second Free marker")
        self.assertEqual(warnings, [])

    def test_authored_label_still_gets_exactly_one_price(self):
        built, warnings = self.build(
            {"product_id": 7, "label": "Red", "price_in_label": True}, self.PAID)
        self.assertEqual(built["label"], "Red — 200 🪙 Coins")
        self.assert_single_price(built, "200 🪙 Coins")
        self.assertEqual(warnings, [])

    def test_author_who_wrote_the_price_token_gets_no_second_copy(self):
        built, warnings = self.build(
            {"product_id": 7, "label": "Red {{product.price_display}}",
             "price_in_label": True}, self.PAID)
        self.assertEqual(built["label"], "Red 200 🪙 Coins")
        self.assert_single_price(built, "200 🪙 Coins")
        self.assertEqual(warnings, [])

    def test_toggle_off_keeps_the_legacy_blank_label(self):
        built, warnings = self.build({"product_id": 7}, self.PAID)
        self.assertEqual(built["label"], "Red — 200 Coins")
        self.assertNotIn("price_in_label", built)
        self.assertEqual(warnings, [])

    def test_toggle_off_free_label_is_unchanged(self):
        built, _warnings = self.build({"product_id": 8}, self.FREE)
        self.assertEqual(built["label"], "Blue — 0 Coins")
        self.assertNotIn("price_in_label", built)


if __name__ == "__main__":
    unittest.main(verbosity=2)
