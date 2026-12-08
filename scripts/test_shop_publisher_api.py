#!/usr/bin/env python3
"""
Shop Publisher — Step 0: the catalog + design-draft preview API, on the real
Flask app, real permissions, real CSRF and a scratch SQLite database (no HTTP
server).

What this locks down
  1.  GET  /api/shop-publisher/catalog serves BOTH pickers plus the fixed
      token catalog; templates arrive as names ONLY (the explicit final Step 0
      contract — Q2#12 closed 2026-09-30: light payload at ~100-template
      scale; the selected template's document is fetched on selection from
      the Embed Builder's existing GET /api/embedbuilder/template/<name> —
      the intentional Step 0 transitional presentation source); products
      arrive in the preserved deterministic sort (the existing `type`-grouped
      order — never reordered client-side) and carry the additive
      `category_id` link (the Slice 1 Shop Category mapping; presentation
      metadata, NEVER publication).
  2.  POST /api/shop-publisher/preview takes a Design draft
      ({presentation, products, action}) and runs the ONE server-side resolver
      — the same module the future publish path must reuse — returning the
      resolved message + the purchase action that will be published
      (shop_buy_<id> entries) + the deterministic warnings.
  3.  The roster contract: products[] is the ROOT-PRODUCT roster; drafts that
      violate the locked rules (option rows in products[], option entries
      without their root in products[], option rows in product_select,
      multi-family option_select) are rejected with 400 + pathed problems.
  4.  The routes are READ-ONLY: no table changes, no audit-log rows.
  5.  Access is LEVEL_OWNER (like the Embed Builder routes) and CSRF still
      applies to the POST.
  6.  Legacy embed_templates rows (bare embed dict) preview correctly.

Run:  python3 scripts/test_shop_publisher_api.py
"""

import asyncio
import time
import unittest

from phase1_support import (
    GUILD, USER, execute, rows, mutation_snapshot, reset_database,
)
import dashboard.app as dashboard

app = dashboard.app
app.config.update(TESTING=True, PROPAGATE_EXCEPTIONS=False)


def seed_template(name, data_json):
    execute("INSERT INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
            (GUILD, name, data_json))


def seed_product(name="VIP Role", kind="role", price=1500, **over):
    columns = {
        "description": "The VIP role.", "price_diamonds": None, "role_id": 99,
        "duration_hours": None, "max_stock": 20, "current_stock": 12,
        "required_level": 5, "rarity": "epic", "icon_url": "https://x/i.png",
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


def draft_for(item_id, template='{"content": "Buy {{product.name}} for {{product.price_display}}!",'
                               '"embeds": [{"title": "{{product.name}}",'
                               '"description": "{{product.description}}"}]}', **over):
    import json
    doc = json.loads(template) if isinstance(template, str) else template
    draft = {
        # The draft presentation carries the template document as-is plus the
        # mode — the shared resolver normalizes (legacy bare embeds included).
        "presentation": {"mode": "per_product", **doc},
        "products": [item_id],
        "action": {"kind": "buttons", "entries": [{"product_id": item_id}]},
    }
    draft.update(over)
    return draft


class ShopPublisherApiTests(unittest.TestCase):
    def setUp(self):
        asyncio.run(reset_database())
        execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update(user={"id": USER, "username": "Step Zero", "avatar": None},
                           guild_id=GUILD, expires_at=time.time() + 7200,
                           csrf_token="step0-csrf")

    def preview(self, payload, csrf=True):
        headers = {"X-CSRF-Token": "step0-csrf"} if csrf else {}
        return self.client.post("/api/shop-publisher/preview", json=payload, headers=headers)

    def test_catalog_groups_products_by_existing_type_only(self):
        seed_template("banner", '{"content": "hi", "embeds": []}')
        seed_product("Zulu", kind="title", price=10)
        seed_product("Alpha", kind="role", price=20)
        seed_product("Midnight", kind="prestige", price=2500, prestige_tier=3)
        response = self.client.get("/api/shop-publisher/catalog")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["templates"], ["banner"],
                         "names-only catalog contract (explicit final Step 0 decision)")
        self.assertEqual([p["name"] for p in data["products"]],
                         ["Alpha", "Midnight", "Zulu"])
        self.assertEqual([p["type"] for p in data["products"]],
                         ["role", "prestige", "title"])
        for field in ("id", "name", "type", "price", "price_diamonds",
                      "enabled", "current_stock", "max_stock",
                      "prestige_tier", "category_id", "option_of_id"):
            self.assertIn(field, data["products"][0], field)

    def test_catalog_products_carry_the_category_link(self):
        """The catalog product rows carry the additive category_id link
        (the Slice 1 mapping; presentation metadata, never publication)."""
        first = seed_product("Wand", kind="item", price=50)
        second = seed_product("Cape", kind="item", price=60)
        execute("UPDATE shop_items SET category_id = 42 WHERE id = ?", (first,))
        data = self.client.get("/api/shop-publisher/catalog").get_json()
        by_id = {p["id"]: p for p in data["products"]}
        self.assertEqual(by_id[first]["category_id"], 42)
        self.assertIsNone(by_id[second]["category_id"],
                          "unassigned products stay uncategorized")
        self.assertEqual(
            set(by_id[first]),
            {"id", "name", "type", "price", "price_diamonds", "enabled",
             "current_stock", "max_stock", "prestige_tier", "featured",
             "category_id", "option_of_id", "app_emoji"},
            "category, option, and prepared-emoji fields are additive catalog metadata")
        self.assertIsNone(by_id[first]["option_of_id"])
        execute("UPDATE shop_items SET category_id = NULL WHERE id = ?", (first,))
        data = self.client.get("/api/shop-publisher/catalog").get_json()
        by_id = {p["id"]: p for p in data["products"]}
        self.assertIsNone(by_id[first]["category_id"],
                          "the link is nullable — unassign reads back as NULL")

    def test_catalog_adds_option_parent_metadata_without_filtering_rows(self):
        root = seed_product("Potion", kind="potion", price=100)
        option = seed_product("7 Days", kind="potion", price=25)
        execute("UPDATE shop_items SET option_of_id=? WHERE id=?", (root, option))
        data = self.client.get("/api/shop-publisher/catalog").get_json()
        by_id = {product["id"]: product for product in data["products"]}
        self.assertIn(root, by_id)
        self.assertIn(option, by_id, "the existing catalog row set remains unchanged")
        self.assertIsNone(by_id[root]["option_of_id"])
        self.assertEqual(by_id[option]["option_of_id"], root)

    def test_catalog_carries_the_fixed_token_catalog(self):
        import utils.shop_publisher as SP
        data = self.client.get("/api/shop-publisher/catalog").get_json()
        self.assertEqual(data["tokens"], SP.token_catalog_payload())
        keys = [t["key"] for t in data["tokens"]]
        self.assertEqual(keys, list(SP.TOKEN_CATALOG),
                         "the UI reference and the resolver cannot drift")

    def test_preview_resolves_a_design_draft_and_returns_the_action(self):
        item_id = seed_product()
        response = self.preview(draft_for(item_id))
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertIs(data["success"], True)
        preview = data["preview"]
        self.assertEqual(preview["mode"], "per_product")
        self.assertEqual(preview["content"], "Buy VIP Role for 1,500 🪙 Coins!")
        self.assertEqual(preview["embeds"][0]["title"], "VIP Role")
        self.assertEqual(preview["embeds"][0]["description"], "The VIP role.")
        action = preview["action"]
        self.assertEqual(action["kind"], "buttons")
        entry = action["entries"][0]
        self.assertEqual(entry["custom_id"], f"shop_buy_{item_id}")
        self.assertEqual(entry["label"], "Buy VIP Role")
        self.assertEqual(entry["style"], "green")
        self.assertIs(entry["free"], False)
        self.assertEqual(preview["warnings"], [])
        used = {u["token"]: u["value"] for u in preview["tokens"]["used"]}
        self.assertEqual(used["{{product.name}}"], "VIP Role")
        self.assertEqual(used["{{product.price_display}}"], "1,500 🪙 Coins")

    def test_preview_matches_the_shared_resolver_byte_for_byte(self):
        import json
        import utils.shop_publisher as SP
        from utils.currency import get_currency_config
        item_id = seed_product()
        draft = draft_for(item_id, '{"content": "{{product.name}} {{product.stock}}", "embeds": []}')
        data = self.preview(draft).get_json()
        row = rows("SELECT id, name, type, price, price_diamonds, enabled, "
                   "current_stock, max_stock, prestige_tier, featured, "
                   "description, duration_hours, required_level, rarity, icon_url, "
                   "option_of_id FROM shop_items WHERE id = ?", (item_id,))[0]
        product = dict(zip(("id", "name", "type", "price", "price_diamonds", "enabled",
                            "current_stock", "max_stock", "prestige_tier", "featured",
                            "description", "duration_hours", "required_level",
                            "rarity", "icon_url", "option_of_id"), row))
        direct = SP.preview_design(draft, {item_id: product},
                                   asyncio.run(get_currency_config(GUILD)))
        self.assertEqual(json.dumps(data["preview"], sort_keys=True),
                         json.dumps(direct, sort_keys=True),
                         "the route must not resolve anything on its own")

    def test_prepared_emoji_preview_and_publication_share_enrichment(self):
        import json
        import os
        from unittest.mock import patch
        from utils import shop_emoji as SE
        from utils import shop_publication as publication

        item_id = seed_product()
        content_hash = "a" * 64
        name = SE.deterministic_emoji_name(content_hash)
        markup = f"<:{name}:5001>"
        design = draft_for(item_id, {
            "content": "{{product.emoji}}",
            "embeds": [{"description": "{{product.emoji}}",
                        "fields": [{"name": "Icon", "value": "{{product.emoji}}"}]}],
        })
        with patch.dict(os.environ, {"DISCORD_CLIENT_ID": "123456789012345678"}):
            execute("INSERT INTO shop_emoji_assets "
                    "(application_id,content_hash,emoji_name,emoji_id,animated,pipeline_version,status) "
                    "VALUES(?,?,?,?,0,?,'ready')",
                    ("123456789012345678", content_hash, name, "5001", SE.PIPELINE_VERSION))
            execute("INSERT INTO shop_emoji_url_aliases "
                    "(application_id,guild_id,source_url,content_hash) VALUES(?,?,?,?)",
                    ("123456789012345678", GUILD, "https://x/i.png", content_hash))
            catalog = self.client.get("/api/shop-publisher/catalog").get_json()
            self.assertEqual(next(p for p in catalog["products"] if p["id"] == item_id)["app_emoji"], markup)
            design_id = execute("INSERT INTO shop_designs (guild_id,name,design_json) VALUES(?,?,?)",
                                (GUILD, "Emoji parity", json.dumps(design)))
            design["id"] = design_id
            execute("UPDATE shop_designs SET design_json=? WHERE id=?", (json.dumps(design), design_id))
            preview_response = self.preview(design)
            self.assertEqual(preview_response.status_code, 200)
            preview = preview_response.get_json()["preview"]
            prepared = publication.prepare_design(GUILD, design_id)
            self.assertEqual(prepared["blocking_errors"], [])
            self.assertEqual(prepared["payload"], publication.message_payload(preview))
            self.assertEqual(prepared["product_emoji_references"], [
                {"id": "5001", "name": name, "animated": False}])
            self.assertEqual(preview["content"], markup)

    def test_preview_warnings_survive_the_api(self):
        item_id = seed_product(description=None, enabled=0, current_stock=0)
        draft = draft_for(item_id, '{"content": "{{nope}} {{product.description}}", "embeds": []}')
        data = self.preview(draft).get_json()
        self.assertEqual([w["code"] for w in data["preview"]["warnings"]],
                         ["product_disabled", "product_out_of_stock",
                          "unknown_token", "empty_value"])

    def test_preview_rejects_static_and_fanned_out_rendered_embed_counts(self):
        first = seed_product("First", kind="custom", price=10)
        static = draft_for(first, template={
            "mode": "frame", "content": "Shop",
            "embeds": [{"title": "Card %d" % index} for index in range(11)],
        })
        response = self.preview(static)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertIs(body["success"], False)
        self.assertNotIn("preview", body)
        self.assertEqual([problem["code"] for problem in body["problems"]],
                         ["presentation_limit"])
        self.assertIn("11 embeds", body["error"])

        product_ids = [seed_product("Root %02d" % index, kind="custom", price=10)
                       for index in range(11)]
        fanned = draft_for(first, template={
            "mode": "per_product", "content": "Shop",
            "embeds": [{"title": "{{product.name}}"}],
        }, products=product_ids, action={
            "kind": "buttons",
            "entries": [{"product_id": product_id} for product_id in product_ids],
        })
        response = self.preview(fanned)
        self.assertEqual(response.status_code, 400)
        self.assertEqual([problem["code"] for problem in response.get_json()["problems"]],
                         ["presentation_limit"])
        self.assertIn("11 embeds", response.get_json()["error"])

    def test_preview_carries_confirmation_flag_and_rejects_non_boolean(self):
        item_id = seed_product()
        draft = draft_for(item_id)
        draft["action"]["require_confirmation"] = True
        response = self.preview(draft)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertIs(response.get_json()["preview"]["action"]["require_confirmation"], True)
        for invalid in (1, "true", None):
            draft["action"]["require_confirmation"] = invalid
            response = self.preview(draft)
            self.assertEqual(response.status_code, 400)
            self.assertIn("invalid_action_confirmation",
                          [problem["code"] for problem in response.get_json()["problems"]])

    def test_product_select_root_roster_and_entry_count_contract(self):
        roots = [seed_product(f"Root {i}", kind="custom", price=100 + i)
                 for i in range(26)]

        def select_payload(ids, roster=None):
            chosen = ids[0] if ids else roots[0]
            return draft_for(
                chosen,
                template={"mode": "frame", "content": "Choose", "embeds": []},
                products=roots if roster is None else roster,
                action={"kind": "product_select",
                        "placeholder": "Choose a product",
                        "entries": [{"product_id": pid} for pid in ids]})

        self.assertEqual(self.preview(select_payload(roots[:2])).status_code, 200)
        self.assertEqual(self.preview(select_payload(roots[:25])).status_code, 200,
                         "the full 25-choice boundary is accepted")
        one_choice = self.preview(select_payload(roots[:1]))
        self.assertEqual(one_choice.status_code, 200,
                         "Discord accepts a Select Menu with a single option")
        too_many = self.preview(select_payload(roots))
        self.assertEqual(too_many.status_code, 400)
        self.assertIn("action_entry_count", [p["code"] for p in too_many.get_json()["problems"]])
        duplicate = self.preview(select_payload([roots[0], roots[0]]))
        self.assertIn("duplicate_entry", [p["code"] for p in duplicate.get_json()["problems"]])
        unrostered = self.preview(select_payload([roots[0], roots[1]], roster=[roots[0]]))
        self.assertIn("entry_not_in_roster", [p["code"] for p in unrostered.get_json()["problems"]])

        option = seed_product("Root option", kind="custom", price=50)
        execute("UPDATE shop_items SET option_of_id=? WHERE id=?", (roots[0], option))
        option_select = self.preview(select_payload([option, roots[1]], roster=[roots[0], roots[1]]))
        self.assertIn("option_in_product_select",
                      [p["code"] for p in option_select.get_json()["problems"]])

    def test_two_select_menus_follow_the_real_catalog_save_preview_publish_and_dispatch_path(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import discord
        from cogs.shop import Shop
        from utils import shop_publication as publication

        category_id = execute(
            "INSERT INTO shop_categories (guild_id,name) VALUES(?,?)",
            (GUILD, "Role colors"),
        )
        color_ids = []
        for index in range(1, 21):
            product_id = seed_product(
                f"Color {index:02d}", kind="color", price=index * 100,
                price_diamonds=5 if index == 10 else None,
                description=f"Role color product {index:02d}",
                role_id=7000 + index,
            )
            execute("UPDATE shop_items SET category_id=? WHERE id=?",
                    (category_id, product_id))
            color_ids.append(product_id)

        before_products = rows(
            "SELECT id,guild_id,name,description,type,price,price_diamonds,role_id,"
            "category_id,option_of_id,enabled,current_stock,max_stock "
            "FROM shop_items WHERE guild_id=? ORDER BY id", (GUILD,))
        catalog_response = self.client.get("/api/shop-publisher/catalog")
        self.assertEqual(catalog_response.status_code, 200)
        catalog_colors = [product for product in catalog_response.get_json()["products"]
                          if product["type"] == "color"]
        self.assertEqual([product["id"] for product in catalog_colors], color_ids)
        self.assertEqual(len({product["id"] for product in catalog_colors}), 20)
        for index, product in enumerate(catalog_colors, start=1):
            self.assertEqual(product["name"], f"Color {index:02d}")
            self.assertEqual(product["price"], index * 100)
            self.assertEqual(product["price_diamonds"], 5 if index == 10 else None)
            self.assertEqual(product["category_id"], category_id)
            self.assertIsNone(product["option_of_id"])

        design = {
            "presentation": {"mode": "frame", "content": "Choose one color", "embeds": []},
            "products": color_ids[:],
            "action": {
                "kind": "product_select",
                "menus": [{"placeholder": "Colors 1–10"},
                          {"placeholder": "Colors 11–20"}],
                "entries": [
                    {"product_id": product_id,
                     "menu_index": 0 if index < 10 else 1,
                     "label": "{{product.name}}",
                     "description": "{{product.price_display}}",
                     "emoji": "🎨"}
                    for index, product_id in enumerate(color_ids)
                ],
            },
        }
        save_response = self.client.post(
            "/api/shop-publisher/designs",
            json={"name": "Twenty colors", "design": design},
            headers={"X-CSRF-Token": "step0-csrf"},
        )
        self.assertEqual(save_response.status_code, 200, save_response.get_data(as_text=True))
        saved = save_response.get_json()["design"]
        design_id = saved["id"]
        self.assertEqual(saved["design"]["action"]["menus"], design["action"]["menus"])
        self.assertEqual(saved["design"]["action"]["entries"], design["action"]["entries"])
        self.assertNotIn("price", saved["design"]["action"]["entries"][0],
                         "saved designs keep product IDs/config only, not commerce snapshots")
        listed = self.client.get("/api/shop-publisher/designs").get_json()["designs"]
        self.assertEqual(next(row for row in listed if row["id"] == design_id)["design"],
                         saved["design"], "a fresh saved-design read restores both menu groups")

        # Menu groups may be uneven; only Discord's per-menu option and row
        # caps are enforced, while the legacy single Select remains compatible.
        for moved_index in (9, 10):
            uneven = {
                **design,
                "action": {
                    **design["action"],
                    "entries": [
                        {**entry, "menu_index": 1 - entry["menu_index"]}
                        if index == moved_index else entry
                        for index, entry in enumerate(design["action"]["entries"])
                    ],
                },
            }
            valid_uneven = self.preview(uneven)
            self.assertEqual(valid_uneven.status_code, 200, valid_uneven.get_data(as_text=True))
            self.assertEqual(sorted(len(menu["entries"]) for menu in
                                     valid_uneven.get_json()["preview"]["action"]["menus"]),
                             [9, 11])

        response = self.preview({**design, "id": design_id})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        preview = response.get_json()["preview"]
        menus = preview["action"]["menus"]
        self.assertEqual([len(menu["entries"]) for menu in menus], [10, 10])
        self.assertEqual([menu["component_custom_id"] for menu in menus],
                         [f"shop_buy_sel_{design_id}_0", f"shop_buy_sel_{design_id}_1"])
        self.assertEqual([[entry["product_id"] for entry in menu["entries"]]
                          for menu in menus], [color_ids[:10], color_ids[10:]])
        published_entries = [entry for menu in menus for entry in menu["entries"]]
        self.assertEqual(len({entry["product_id"] for entry in published_entries}), 20,
                         "no color product ID is lost or repeated between menus")
        self.assertEqual([entry["label"] for entry in published_entries],
                         [f"Color {index:02d}" for index in range(1, 21)])
        expected_descriptions = [
            "5 💎 Diamonds" if index == 10 else f"{index * 100:,} 🪙 Coins"
            for index in range(1, 21)
        ]
        self.assertEqual([entry["description"] for menu in menus for entry in menu["entries"]],
                         expected_descriptions)
        self.assertEqual([entry["emoji"] for menu in menus for entry in menu["entries"]],
                         ["🎨"] * 20)
        self.assertEqual([option["value"] for row in publication.message_payload(preview)["components"]
                          for option in row["components"][0]["options"]],
                         [f"shop_buy_{product_id}" for product_id in color_ids])

        prepared = publication.prepare_design(GUILD, design_id)
        self.assertEqual(prepared["blocking_errors"], [])
        self.assertEqual(prepared["payload"], publication.message_payload(preview))
        self.assertEqual([len(row["components"][0]["options"])
                          for row in prepared["payload"]["components"]], [10, 10])
        self.assertEqual(rows(
            "SELECT id,guild_id,name,description,type,price,price_diamonds,role_id,"
            "category_id,option_of_id,enabled,current_stock,max_stock "
            "FROM shop_items WHERE guild_id=? ORDER BY id", (GUILD,)),
            before_products, "save, preview and publication preparation never rewrite shop_items")

        # Feed each actual prepared Discord component/value to the live Shop
        # interaction handler. Only process_purchase is mocked: no account is
        # charged, while menu-specific dispatch must preserve the chosen ID.
        shop = Shop.__new__(Shop)
        for menu_index, option_index in ((0, 4), (1, 6)):
            component = prepared["payload"]["components"][menu_index]["components"][0]
            option = component["options"][option_index]
            interaction = SimpleNamespace(
                type=discord.InteractionType.component,
                data={"custom_id": component["custom_id"], "values": [option["value"]]},
            )
            with patch("cogs.shop.process_purchase", new_callable=AsyncMock) as purchase:
                asyncio.run(Shop.on_interaction(shop, interaction))
                purchase.assert_awaited_once_with(interaction, color_ids[menu_index * 10 + option_index])

    def test_option_select_is_one_rostered_root_and_direct_options_only(self):
        root = seed_product("Health Potion", kind="potion", price=100)
        other_root = seed_product("Mana Potion", kind="potion", price=120)
        options = [seed_product(f"Health option {i}", kind="potion", price=10 + i)
                   for i in range(26)]
        for option in options:
            execute("UPDATE shop_items SET option_of_id=? WHERE id=?", (root, option))
        other_option = seed_product("Mana option", kind="potion", price=15)
        execute("UPDATE shop_items SET option_of_id=? WHERE id=?", (other_root, other_option))

        def option_payload(entries, roster):
            return {
                "presentation": {"mode": "frame", "content": "Pick a duration", "embeds": []},
                "products": roster,
                "action": {"kind": "option_select", "placeholder": "Choose duration",
                           "entries": entries},
            }

        entries25 = [{"product_id": pid, "label": f"Choice {i}",
                      "description": f"Description {i}", "emoji": "⏳"}
                     for i, pid in enumerate(options[:25])]
        valid = self.preview(option_payload(entries25, [root]))
        self.assertEqual(valid.status_code, 200, valid.get_data(as_text=True))
        descriptor = valid.get_json()["preview"]["action"]
        self.assertEqual(descriptor["kind"], "option_select")
        self.assertEqual(descriptor["placeholder"], "Choose duration")
        self.assertEqual([entry["product_id"] for entry in descriptor["entries"]], options[:25])
        self.assertEqual([entry["custom_id"] for entry in descriptor["entries"]],
                         [f"shop_buy_{pid}" for pid in options[:25]])

        one_option = self.preview(option_payload(entries25[:1], [root]))
        self.assertEqual(one_option.status_code, 200,
                         "Option Select accepts Discord's one-option minimum")
        too_many = self.preview(option_payload(entries25 + [
            {"product_id": options[25]}], [root]))
        self.assertIn("action_entry_count", [p["code"] for p in too_many.get_json()["problems"]])
        duplicate = self.preview(option_payload(
            [{"product_id": options[0]}, {"product_id": options[0]}], [root]))
        self.assertIn("duplicate_entry", [p["code"] for p in duplicate.get_json()["problems"]])
        root_entry = self.preview(option_payload(
            [{"product_id": root}, {"product_id": options[0]}], [root]))
        self.assertIn("root_in_option_select",
                      [p["code"] for p in root_entry.get_json()["problems"]])
        other_family = self.preview(option_payload(
            [{"product_id": options[0]}, {"product_id": other_option}],
            [root, other_root]))
        self.assertIn("option_select_multi_family",
                      [p["code"] for p in other_family.get_json()["problems"]])
        unrostered = self.preview(option_payload(
            [{"product_id": options[0]}, {"product_id": options[1]}], [other_root]))
        self.assertIn("option_outside_roster",
                      [p["code"] for p in unrostered.get_json()["problems"]])

    def test_roster_rejects_option_rows_and_rogue_entries(self):
        """The locked roster contract at the route: option rows cannot be
        roster products, and an option entry needs its root in products[].
        the persisted option_of_id field is loaded into preview rows, so
        this pins the route's 400 + problems shape alongside the pure suite."""
        item_id = seed_product()
        other_id = seed_product("Sword", kind="custom", price=250)

        # Malformed roster/action shapes are 400s with pathed problems.
        for payload, expected_code in (
            (draft_for(item_id, products=[]), "empty_roster"),
            (draft_for(item_id, products=["101"]), "invalid_product_ref"),
            (draft_for(item_id, products=[item_id, 999]), "unknown_product"),
            (draft_for(item_id, products=[item_id],
                       action={"kind": "menus", "entries": []}), "unknown_action_kind"),
            (draft_for(item_id, products=[other_id],
                       action={"kind": "buttons",
                               "entries": [{"product_id": item_id}]}), "entry_not_in_roster"),
        ):
            with self.subTest(expected_code=expected_code):
                response = self.preview(payload)
                self.assertEqual(response.status_code, 400)
                body = response.get_json()
                self.assertIs(body["success"], False)
                self.assertIn(expected_code, [p["code"] for p in body["problems"]])
                self.assertTrue(body["error"])

    def test_missing_or_malformed_draft_parts_are_400_never_500(self):
        item_id = seed_product()
        for payload in ({}, {"presentation": "x"}, {"presentation": {}},
                        {"presentation": {}, "products": "x"},
                        {"presentation": {}, "products": []},
                        {"presentation": {}, "products": [True]},
                        {"presentation": {}, "products": ["3"]},
                        {"presentation": {}, "products": [1.5]},
                        {"presentation": {}, "products": [item_id]},
                        {"presentation": {}, "products": [item_id], "action": []}):
            with self.subTest(payload=payload):
                response = self.preview(payload)
                self.assertEqual(response.status_code, 400)
                self.assertIs(response.get_json()["success"], False)
                self.assertTrue(response.get_json()["error"])

    def test_legacy_bare_embed_rows_preview_as_one_embed(self):
        item_id = seed_product()
        draft = draft_for(item_id, {"title": "Only an embed", "description": "old"})
        data = self.preview(draft).get_json()
        self.assertEqual(len(data["preview"]["embeds"]), 1)
        self.assertEqual(data["preview"]["embeds"][0]["title"], "Only an embed")

    def test_preview_and_catalog_are_read_only(self):
        item_id = seed_product()
        before = mutation_snapshot()
        before_audit = rows("SELECT * FROM audit_log")
        self.assertEqual(self.preview(draft_for(item_id)).status_code, 200)
        self.assertEqual(self.client.get("/api/shop-publisher/catalog").status_code, 200)
        self.assertEqual(mutation_snapshot(), before,
                         "previewing must never touch a store")
        self.assertEqual(rows("SELECT * FROM audit_log"), before_audit,
                         "previewing is not an action worth an audit row")

    def test_csrf_is_still_enforced_on_preview(self):
        item_id = seed_product()
        before = mutation_snapshot()
        response = self.preview(draft_for(item_id), csrf=False)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(mutation_snapshot(), before)

    def test_owner_level_is_required_on_both_routes(self):
        item_id = seed_product()
        execute("UPDATE dashboard_users SET permission_level='admin'")
        self.assertEqual(self.client.get("/api/shop-publisher/catalog").status_code, 403)
        self.assertEqual(self.preview(draft_for(item_id)).status_code, 403)
        execute("UPDATE dashboard_users SET permission_level='moderator'")
        self.assertEqual(self.client.get("/api/shop-publisher/catalog").status_code, 403)
        execute("DELETE FROM dashboard_users")
        self.assertEqual(self.preview(draft_for(item_id)).status_code, 403)

    def test_products_from_another_guild_are_invisible(self):
        execute("INSERT INTO shop_items (guild_id, name, type, price) "
                "VALUES (9999, 'Elsewhere', 'role', 5)")
        elsewhere = rows("SELECT id FROM shop_items")[0][0]
        data = self.client.get("/api/shop-publisher/catalog").get_json()
        self.assertEqual(data["products"], [])
        response = self.preview(draft_for(elsewhere))
        self.assertEqual(response.status_code, 400)
        self.assertIn("unknown_product",
                      [p["code"] for p in response.get_json()["problems"]],
                      "cross-guild ids are invisible, not leaking")

    def test_shop_designer_page_loads_the_runtime_template_and_pair_controls(self):
        response = self.client.get("/shop-designer")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        html = response.get_data(as_text=True)
        self.assertIn('data-page-module="shop-designer"', html)
        self.assertIn("js/shop-designer.js", html)
        self.assertIn('id="sd-action-menus"', html)
        self.assertIn("Add Select Menu", html)
        self.assertIn("up to five component rows", html)

    def test_publisher_page_route_removed(self):
        # The standalone /shop-publisher page has been retired.
        # Verify it returns 404 (Not Found) instead of 200 or 403.
        response = self.client.get("/shop-publisher")
        self.assertEqual(response.status_code, 404,
                        "Legacy /shop-publisher page route should be removed")

    def test_publisher_page_route_removed_no_permission_check(self):
        # Even with admin permissions, the retired route should not exist.
        execute("UPDATE dashboard_users SET permission_level='admin'")
        response = self.client.get("/shop-publisher")
        self.assertEqual(response.status_code, 404,
                        "Legacy /shop-publisher page route should be removed for all users")


if __name__ == "__main__":
    unittest.main(verbosity=2)
