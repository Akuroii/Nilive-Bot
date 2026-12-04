#!/usr/bin/env python3
"""Runtime contract for Shop Designer's multi-Select Menu purchase path.

Exercises the real resolver, publication component serializer, and Shop
on_interaction dispatch. Discord delivery and the purchase transaction are
mocked: this verifies the existing handler receives each selected product ID
without making a live purchase.

Run: python3 scripts/test_shop_select_menus.py
"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Point all database-backed imports at the repository's isolated scratch DB.
import phase1_support  # noqa: F401,E402

import discord
from cogs.shop import Shop
from utils import shop_publication as publication
from utils import shop_publisher as publisher

CURRENCY = {
    "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
    "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
}
COLORS = {
    product_id: {
        "id": product_id,
        "name": f"Color {product_id:02d}",
        "type": "color",
        "price": product_id * 100,
        "price_diamonds": None,
        "enabled": 1,
        "current_stock": None,
        "max_stock": None,
        "description": f"Description {product_id:02d}",
        "option_of_id": None,
        "role_id": 5000 + product_id,
    }
    for product_id in range(1, 21)
}
DESIGN = {
    "id": 42,
    "presentation": {"mode": "frame", "content": "Choose a color", "embeds": []},
    "products": list(COLORS),
    "action": {
        "kind": "product_select",
        "menus": [
            {"placeholder": "Choose colors 1–10"},
            {"placeholder": "Choose colors 11–20"},
        ],
        "entries": [
            {
                "product_id": product_id,
                "menu_index": 0 if product_id <= 10 else 1,
                "label": "{{product.name}}",
                "description": "{{product.price_display}}",
                "emoji": "🎨",
            }
            for product_id in COLORS
        ],
    },
}


class MultiSelectMenuRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.shop = Shop.__new__(Shop)

    async def test_preview_publish_components_and_both_purchase_callbacks(self):
        problems = publisher.validate_design(DESIGN, COLORS)
        self.assertEqual(problems, [], f"design validation failed: {problems}")

        resolved = publisher.preview_design(DESIGN, COLORS, CURRENCY)
        self.assertEqual([len(menu["entries"]) for menu in resolved["action"]["menus"]], [10, 10])
        payload = publication.message_payload(resolved)
        components = payload["components"]

        # Each string select occupies its own Action Row. Both are single-choice
        # and together use only two of Discord's five available component rows.
        self.assertEqual(len(components), 2)
        self.assertLessEqual(len(components), 5)
        select_components = [row["components"][0] for row in components]
        self.assertEqual([component["type"] for component in select_components], [3, 3])
        self.assertEqual([component["max_values"] for component in select_components], [1, 1])
        self.assertEqual([component["min_values"] for component in select_components], [1, 1])
        self.assertEqual([component["custom_id"] for component in select_components],
                         ["shop_buy_sel_42_0", "shop_buy_sel_42_1"])
        self.assertEqual([len(component["options"]) for component in select_components], [10, 10])

        option_values = [option["value"] for component in select_components
                         for option in component["options"]]
        self.assertEqual(option_values, [f"shop_buy_{product_id}" for product_id in COLORS])
        self.assertEqual(len(set(option_values)), 20, "color option value duplicated")
        self.assertEqual(
            [option["label"] for option in select_components[0]["options"]],
            [f"Color {product_id:02d}" for product_id in range(1, 11)],
        )
        self.assertEqual(
            [option["label"] for option in select_components[1]["options"]],
            [f"Color {product_id:02d}" for product_id in range(11, 21)],
        )
        self.assertEqual(
            [option["description"] for component in select_components
             for option in component["options"]],
            [f"{product_id * 100:,} 🪙 Coins" for product_id in COLORS],
        )
        self.assertEqual([component["placeholder"] for component in select_components],
                         ["Choose colors 1–10", "Choose colors 11–20"])

        # Simulate a user making one selection from each published component.
        # The real component listener must pass that option's existing shop_buy
        # item id into process_purchase, regardless of which menu was clicked.
        for menu_index, option_index in ((0, 4), (1, 6)):
            component = select_components[menu_index]
            option = component["options"][option_index]
            interaction = SimpleNamespace(
                type=discord.InteractionType.component,
                data={"custom_id": component["custom_id"], "values": [option["value"]]},
            )
            with patch("cogs.shop.process_purchase", new_callable=AsyncMock) as purchase:
                await Shop.on_interaction(self.shop, interaction)
                selected_id = int(option["value"].removeprefix("shop_buy_"))
                purchase.assert_awaited_once_with(interaction, selected_id)
                self.assertEqual(selected_id, 5 if menu_index == 0 else 17)

    async def test_invalid_menu_assignments_cannot_build_a_usable_design(self):
        broken = {
            **DESIGN,
            "action": {
                **DESIGN["action"],
                "entries": [
                    {**entry, "menu_index": 2} if index == 0 else entry
                    for index, entry in enumerate(DESIGN["action"]["entries"])
                ],
            },
        }
        codes = {problem["code"] for problem in publisher.validate_design(broken, COLORS)}
        self.assertIn("invalid_menu_index", codes)

    async def test_three_select_menus_publish_and_dispatch_each_group(self):
        design = {
            "id": 314,
            "presentation": {"mode": "frame", "content": "Pick a color", "embeds": []},
            "products": list(COLORS),
            "action": {
                "kind": "product_select",
                "menus": [{"placeholder": "First group"},
                          {"placeholder": "Middle group"},
                          {"placeholder": "Final group"}],
                "entries": [
                    {"product_id": product_id,
                     "menu_index": 0 if product_id <= 6 else (1 if product_id <= 13 else 2),
                     "label": f"Color {product_id:02d}"}
                    for product_id in COLORS
                ],
            },
        }
        self.assertEqual(publisher.validate_design(design, COLORS), [])
        resolved = publisher.preview_design(design, COLORS, CURRENCY)
        payload = publication.message_payload(resolved)
        self.assertEqual(len(payload["components"]), 3)
        selects = [row["components"][0] for row in payload["components"]]
        self.assertEqual([len(component["options"]) for component in selects], [6, 7, 7])
        self.assertEqual([component["custom_id"] for component in selects],
                         ["shop_buy_sel_314_0", "shop_buy_sel_314_1", "shop_buy_sel_314_2"])
        self.assertEqual([component["placeholder"] for component in selects],
                         ["First group", "Middle group", "Final group"])

        for menu_index, option_index, expected_id in ((0, 5, 6), (1, 3, 10), (2, 6, 20)):
            component = selects[menu_index]
            option = component["options"][option_index]
            interaction = SimpleNamespace(
                type=discord.InteractionType.component,
                data={"custom_id": component["custom_id"], "values": [option["value"]]},
            )
            with patch("cogs.shop.process_purchase", new_callable=AsyncMock) as purchase:
                await Shop.on_interaction(self.shop, interaction)
                purchase.assert_awaited_once_with(interaction, expected_id)

    async def test_five_menus_accept_twenty_five_choices_each_and_publish_all_values(self):
        product_rows = {
            product_id: {
                **COLORS[1],
                "id": product_id,
                "name": f"Product {product_id:03d}",
                "price": product_id * 10,
            }
            for product_id in range(1, 126)
        }
        design = {
            "id": 314,
            "presentation": {"mode": "frame", "content": "Choose an item", "embeds": []},
            "products": list(product_rows),
            "action": {
                "kind": "product_select",
                "menus": [{"placeholder": f"Menu {index + 1}"} for index in range(5)],
                "entries": [
                    {"product_id": product_id, "menu_index": (product_id - 1) // 25,
                     "label": f"Item {product_id:03d}"}
                    for product_id in product_rows
                ],
            },
        }
        self.assertEqual(publisher.validate_design(design, product_rows), [])
        resolved = publisher.preview_design(design, product_rows, CURRENCY)
        payload = publication.message_payload(resolved)
        self.assertEqual(len(payload["components"]), 5)
        selects = [row["components"][0] for row in payload["components"]]
        self.assertEqual([len(component["options"]) for component in selects], [25] * 5)
        self.assertEqual([component["custom_id"] for component in selects],
                         [f"shop_buy_sel_314_{index}" for index in range(5)])
        self.assertEqual(
            [option["value"] for component in selects for option in component["options"]],
            [f"shop_buy_{product_id}" for product_id in product_rows],
        )
        self.assertEqual(len({option["value"] for component in selects
                              for option in component["options"]}), 125)

        for menu_index in range(5):
            component = selects[menu_index]
            option = component["options"][-1]
            interaction = SimpleNamespace(
                type=discord.InteractionType.component,
                data={"custom_id": component["custom_id"], "values": [option["value"]]},
            )
            expected_id = 25 * menu_index + 25
            with patch("cogs.shop.process_purchase", new_callable=AsyncMock) as purchase:
                await Shop.on_interaction(self.shop, interaction)
                purchase.assert_awaited_once_with(interaction, expected_id)

    async def test_existing_single_select_contract_stays_unchanged(self):
        old_design = {
            "products": [1, 2],
            "presentation": {"mode": "frame", "content": "", "embeds": []},
            "action": {"kind": "product_select", "placeholder": "Choose one",
                       "entries": [{"product_id": 1}, {"product_id": 2}]},
        }
        resolved = publisher.preview_design(old_design, COLORS, CURRENCY)
        self.assertEqual(resolved["action"]["component_custom_id"], "shop_buy_sel_0")
        self.assertNotIn("menus", resolved["action"])
        payload = publication.message_payload(resolved)
        self.assertEqual(len(payload["components"]), 1)
        self.assertEqual(len(payload["components"][0]["components"][0]["options"]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
