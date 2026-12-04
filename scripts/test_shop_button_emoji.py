#!/usr/bin/env python3
"""Button custom emoji contract from Designer label through Discord payload.

No live Discord request, database write, purchase, or publication is made.
Run: python3 scripts/test_shop_button_emoji.py
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import phase1_support  # noqa: F401,E402
from utils import shop_publication as publication
from utils import shop_publisher as publisher

CURRENCY = {
    "coins": {"key": "balance", "name": "Coins", "emoji": "🪙"},
    "diamonds": {"key": "diamonds", "name": "Diamonds", "emoji": "💎"},
}
STATIC = "<:coin:123456789012345678>"
ANIMATED = "<a:loading:123456789012345679>"
PRESTIGE_VI = "<:PRESTIGEVI:1575899124119773355>"

PRODUCTS = {
    product_id: {
        "id": product_id,
        "name": f"Product {product_id}",
        "type": "custom",
        "price": 100 * product_id,
        "price_diamonds": None,
        "enabled": 1,
        "current_stock": None,
        "max_stock": None,
        "option_of_id": None,
    }
    for product_id in range(1, 6)
}


class ButtonEmojiRuntimeTests(unittest.TestCase):
    def design(self, entries):
        return {
            "id": 314,
            "presentation": {"mode": "frame", "content": "Buy products", "embeds": []},
            "products": list(PRODUCTS),
            "action": {"kind": "buttons", "entries": entries},
        }

    def test_unicode_and_custom_emojis_match_the_published_button_component(self):
        design = self.design([
            {"product_id": 1, "label": f"Buy {STATIC}"},
            {"product_id": 2, "label": ANIMATED},
            {"product_id": 3, "label": "🛍️ Purchase"},
            {"product_id": 4, "label": "Buy", "emoji": "🪙"},
            {"product_id": 5, "label": f"Buy {STATIC} now"},
        ])
        self.assertEqual(publisher.validate_design(design, PRODUCTS), [])

        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        entries = preview["action"]["entries"]
        self.assertEqual([entry["label"] for entry in entries],
                         ["Buy", "", "🛍️ Purchase", "Buy", "Buy now"])
        self.assertEqual([entry["emoji"] for entry in entries],
                         [STATIC, ANIMATED, "", "🪙", STATIC])

        payload = publication.message_payload(preview)
        rows = payload["components"]
        self.assertEqual(len(rows), 1)
        buttons = rows[0]["components"]
        self.assertEqual(len(buttons), 5)
        self.assertEqual([button["custom_id"] for button in buttons],
                         [f"shop_buy_{product_id}" for product_id in PRODUCTS])

        self.assertEqual(buttons[0]["label"], "Buy")
        self.assertEqual(buttons[0]["emoji"], {"id": "123456789012345678", "name": "coin"})
        self.assertNotIn("label", buttons[1], "custom emoji can be published without text")
        self.assertEqual(buttons[1]["emoji"], {
            "id": "123456789012345679", "name": "loading", "animated": True,
        })
        self.assertEqual(buttons[2]["label"], "🛍️ Purchase",
                         "Unicode emoji typed as label text remains ordinary label text")
        self.assertNotIn("emoji", buttons[2])
        self.assertEqual(buttons[3]["label"], "Buy")
        self.assertEqual(buttons[3]["emoji"], {"name": "🪙"})
        self.assertEqual(buttons[4]["label"], "Buy now")
        self.assertEqual(buttons[4]["emoji"], buttons[0]["emoji"])
        self.assertFalse(any("<:coin:" in button.get("label", "") or
                             "<a:loading:" in button.get("label", "")
                             for button in buttons),
                         "custom emoji markup never leaks into the published label")

    def test_prestige_vi_emoji_matches_preview_and_published_button(self):
        design = self.design([
            {"product_id": 1, "label": f"Prestige {PRESTIGE_VI}"},
            {"product_id": 2, "label": "Buy", "emoji": "🛒"},
        ])
        self.assertEqual(publisher.validate_design(design, PRODUCTS), [])

        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        entries = preview["action"]["entries"]
        self.assertEqual([entry["label"] for entry in entries], ["Prestige", "Buy"])
        self.assertEqual([entry["emoji"] for entry in entries], [PRESTIGE_VI, "🛒"])

        buttons = [button for row in publication.message_payload(preview)["components"]
                   for button in row["components"]]
        self.assertEqual(buttons[0]["label"], "Prestige")
        self.assertEqual(buttons[0]["emoji"], {
            "id": "1575899124119773355", "name": "PRESTIGEVI",
        })
        self.assertEqual(buttons[1]["label"], "Buy")
        self.assertEqual(buttons[1]["emoji"], {"name": "🛒"},
                         "the neighboring button keeps its configured emoji")

    def test_unicode_emoji_fields_accept_complete_sequences_and_reject_plain_text(self):
        family = "👨‍👩‍👧‍👦"
        unicode_values = ("🪙", "❤️", family, "🧑🏽‍🚀", "1️⃣", "🏳️‍🌈")
        for value in unicode_values:
            with self.subTest(value=value):
                self.assertEqual(publisher._button_emoji_field(value), (value, ""))

        self.assertEqual(publisher._button_emoji_field("plain words"),
                         ("", "plain words"))
        self.assertEqual(publisher._button_emoji_field(""), ("", ""))
        self.assertEqual(publisher._button_emoji_field("   "), ("", ""))
        self.assertEqual(publisher._button_emoji_field(STATIC), (STATIC, ""))
        self.assertEqual(publisher._button_emoji_field(ANIMATED), (ANIMATED, ""))
        self.assertEqual(publisher._button_emoji_field("<:coin:not-a-snowflake>"),
                         ("", "<:coin:not-a-snowflake>"))

        design = self.design([
            {"product_id": 1, "label": "Buy", "emoji": "plain words"},
            {"product_id": 2, "label": "Buy", "emoji": ""},
        ])
        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        entries = preview["action"]["entries"]
        self.assertEqual([entry["emoji"] for entry in entries], ["", ""])
        warning = [item for item in preview["warnings"]
                   if item["code"] == "invalid_button_emoji"]
        self.assertEqual(len(warning), 1)
        self.assertEqual(warning[0]["path"], "action.entries.0.emoji")
        buttons = [row["components"] for row in publication.message_payload(preview)["components"]]
        self.assertNotIn("emoji", buttons[0][0],
                         "invalid free-form text cannot reach the Discord component payload")
        self.assertNotIn("emoji", buttons[0][1], "an empty value remains no emoji")

    def test_select_option_emoji_preview_descriptor_matches_discord_payload(self):
        family = "👨‍👩‍👧‍👦"
        design = {
            "id": 314,
            "presentation": {"mode": "frame", "content": "Pick one", "embeds": []},
            "products": list(PRODUCTS),
            "action": {
                "kind": "product_select",
                "placeholder": "Choose a sample",
                "entries": [
                    {"product_id": 1, "label": "Family choice", "emoji": family},
                    {"product_id": 2, "label": "Static choice", "emoji": STATIC},
                    {"product_id": 3, "label": "Animated choice", "emoji": ANIMATED},
                    {"product_id": 4, "label": "Plain-text choice", "emoji": "not an emoji"},
                    {"product_id": 5, "label": "Malformed token", "emoji": "<:coin:bad-id>"},
                ],
            },
        }
        self.assertEqual(publisher.validate_design(design, PRODUCTS), [])
        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        built_entries = preview["action"]["entries"]
        self.assertEqual([entry["emoji"] for entry in built_entries],
                         [family, STATIC, ANIMATED, "", ""])
        warnings = [warning for warning in preview["warnings"]
                    if warning["code"] == "invalid_select_emoji"]
        self.assertEqual(len(warnings), 2)

        component = publication.message_payload(preview)["components"][0]["components"][0]
        self.assertEqual(component["placeholder"], "Choose a sample")
        self.assertEqual([option["label"] for option in component["options"]],
                         ["Family choice", "Static choice", "Animated choice",
                          "Plain-text choice", "Malformed token"])
        self.assertEqual(component["options"][0]["emoji"], {"name": family})
        self.assertEqual(component["options"][1]["emoji"],
                         {"id": "123456789012345678", "name": "coin"})
        self.assertEqual(component["options"][2]["emoji"], {
            "id": "123456789012345679", "name": "loading", "animated": True,
        })
        self.assertNotIn("emoji", component["options"][3])
        self.assertNotIn("emoji", component["options"][4])
        self.assertEqual([option["value"] for option in component["options"]],
                         [f"shop_buy_{product_id}" for product_id in PRODUCTS])

    def test_duplicate_custom_emojis_and_conflicting_emoji_field_are_reported(self):
        design = self.design([
            {"product_id": 1,
             "label": f"Get {STATIC} now {ANIMATED}",
             "emoji": "🪙"},
            {"product_id": 2,
             "label": f"Get {STATIC} twice {STATIC}"},
        ])
        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        entries = preview["action"]["entries"]
        self.assertEqual([entry["label"] for entry in entries], ["Get now", "Get twice"])
        self.assertEqual([entry["emoji"] for entry in entries], [STATIC, STATIC])
        warnings = [warning for warning in preview["warnings"]
                    if warning["code"] == "invalid_button_emoji"]
        self.assertEqual(len(warnings), 3,
                         "extra label tokens and a competing Emoji field are visible warnings")

        buttons = [row["components"] for row in publication.message_payload(preview)["components"]]
        buttons = [button for row in buttons for button in row]
        self.assertEqual([button["emoji"] for button in buttons], [
            {"id": "123456789012345678", "name": "coin"},
            {"id": "123456789012345678", "name": "coin"},
        ])
        self.assertTrue(all(STATIC not in button.get("label", "") and
                            ANIMATED not in button.get("label", "")
                            for button in buttons))

    def test_free_button_without_a_label_keeps_the_existing_free_label(self):
        free_row = {**PRODUCTS[1], "price": 0, "price_diamonds": None}
        design = {
            "id": 314,
            "presentation": {"mode": "frame", "content": "Free item", "embeds": []},
            "products": [free_row["id"]],
            "action": {"kind": "buttons", "entries": [{"product_id": free_row["id"]}]},
        }
        preview = publisher.preview_design(design, {free_row["id"]: free_row}, CURRENCY)
        self.assertEqual(preview["action"]["entries"][0]["label"], "𝐅𝐫𝐞𝐞")
        button = publication.message_payload(preview)["components"][0]["components"][0]
        self.assertEqual(button["label"], "𝐅𝐫𝐞𝐞")
        self.assertNotIn("emoji", button)

    def test_invalid_token_is_removed_and_reported_without_a_broken_component(self):
        design = self.design([
            {"product_id": 1, "label": "Buy <:coin:not-a-number>"},
        ])
        self.assertEqual(publisher.validate_design(design, PRODUCTS), [])
        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        self.assertEqual(preview["action"]["entries"][0]["label"], "Buy")
        self.assertEqual(preview["action"]["entries"][0]["emoji"], "")
        self.assertIn("invalid_button_emoji", [warning["code"] for warning in preview["warnings"]])
        button = publication.message_payload(preview)["components"][0]["components"][0]
        self.assertEqual(button["label"], "Buy")
        self.assertNotIn("emoji", button)
        self.assertNotIn("<:coin:", button["label"])

    def test_invalid_emoji_only_label_falls_back_to_a_valid_button_label(self):
        design = self.design([
            {"product_id": 1, "label": "<a:loading:invalid-id>"},
        ])
        preview = publisher.preview_design(design, PRODUCTS, CURRENCY)
        entry = preview["action"]["entries"][0]
        self.assertEqual(entry["label"], "Buy Product 1")
        self.assertEqual(entry["emoji"], "")
        button = publication.message_payload(preview)["components"][0]["components"][0]
        self.assertEqual(button["label"], "Buy Product 1")
        self.assertNotIn("emoji", button)
        self.assertIn("invalid_button_emoji", [warning["code"] for warning in preview["warnings"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
