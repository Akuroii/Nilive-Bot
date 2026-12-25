"""Decorated six-tab Inventory panel (discord.py object stubs).

Verifies the agreed embed presentation + component behaviour without any
Discord socket. Builds the real embeds/views from cogs.wallet.

Usage:
    PYTHONPATH=. python scripts/test_inventory_panel.py
"""
import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("OWNER_ID", "999999999")
os.environ.setdefault("SECRET_KEY", "testsecretkey0123456789abcdef0123456789")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord  # noqa: E402

from cogs import wallet  # noqa: E402


def entry(name, key, *, item_type="custom", timed=False, category=None,
          quantity=1, rarity="common", icon_url="", app_emoji="",
          metadata=None):
    return {"id": int(key.split(":")[1]) if ":" in key else 1, "entry_key": key,
            "item_name": name, "item_type": item_type, "quantity": quantity,
            "timed": timed,
            "expires_at": "2035-01-01 00:00:00+00:00" if timed else None,
            "metadata": metadata if metadata is not None else ({"category": category} if category else {}),
            "category": category, "rarity": rarity, "icon_url": icon_url,
            "app_emoji": app_emoji}


class EmbedTests(unittest.TestCase):
    def test_smallcaps_labels_on_all_tab_buttons(self):
        view = wallet.InventoryView(1, 2, wallet.TAB_TITLES, [], None, None, 0, 1)
        buttons = {x.tab: x for x in view.children
                   if isinstance(x, wallet.InventoryTabButton)}
        self.assertEqual(buttons[wallet.TAB_ITEMS].label, "ɪᴛᴇᴍꜱ")
        self.assertEqual(buttons[wallet.TAB_COLORS].label, "ᴄᴏʟᴏʀꜱ")
        self.assertEqual(buttons[wallet.TAB_POTIONS].label, "ᴘᴏᴛɪᴏɴꜱ")
        self.assertEqual(buttons[wallet.TAB_TITLES].label, "ᴛɪᴛʟᴇꜱ")
        self.assertEqual(buttons[wallet.TAB_EQUIPPED].label, "ᴇǫᴜɪᴘᴘᴇᴅ")
        self.assertEqual(buttons[wallet.TAB_HISTORY].label, "ʜɪꜱᴛᴏʀʏ")
        view.stop()

    def test_colors_button_uses_the_exact_required_emoji(self):
        """The COLORS glyph is an exact token, not "an emoji that parses".

        A wrong-but-valid snowflake produces a working button with the wrong
        picture, so the assertion pinned at the dict level alone would still
        pass if someone reused a neighbouring ID. This checks the string the
        payload actually carries, and the id discord.py will render.
        """
        required = "<:colorsbuttnonero:1577807407646507038>"
        self.assertEqual(wallet.TAB_META[wallet.TAB_COLORS]["emoji"], required)
        view = wallet.InventoryView(1, 2, wallet.TAB_ITEMS, [], None, None, 0, 1)
        colors = next(x for x in view.children
                      if isinstance(x, wallet.InventoryTabButton)
                      and x.tab == wallet.TAB_COLORS)
        self.assertEqual(str(colors.emoji), required)
        self.assertEqual(colors.emoji.id, 1577807407646507038)
        self.assertEqual(colors.emoji.name, "colorsbuttnonero")
        self.assertFalse(colors.emoji.animated)
        # The neighbouring tab glyphs must not have been disturbed.
        self.assertEqual(
            wallet.TAB_META[wallet.TAB_ITEMS]["emoji"],
            "<:Teko_Item:1570928394454040597>")
        view.stop()

    def test_prestige_button_uses_the_exact_custom_emoji(self):
        required = "<:PRESTIGEVI:1575899124119773355>"
        self.assertEqual(wallet.TAB_META[wallet.TAB_PRESTIGE]["emoji"], required)
        view = wallet.InventoryView(1, 2, wallet.TAB_ITEMS, [], None, None, 0, 1)
        prestige = next(x for x in view.children
                        if isinstance(x, wallet.InventoryTabButton)
                        and x.tab == wallet.TAB_PRESTIGE)
        self.assertEqual(str(prestige.emoji), required)
        self.assertEqual(prestige.emoji.id, 1575899124119773355)
        self.assertEqual(prestige.emoji.name, "PRESTIGEVI")
        self.assertFalse(prestige.emoji.animated)
        expected_others = {
            wallet.TAB_ITEMS: "<:Teko_Item:1570928394454040597>",
            wallet.TAB_COLORS: "<:colorsbuttnonero:1577807407646507038>",
            wallet.TAB_POTIONS: "<:xp_potion:1576417373206872065>",
            wallet.TAB_TITLES: "<:NameTag:1562903247998427156>",
            wallet.TAB_EQUIPPED: "<:equip:1585828875802517514>",
            wallet.TAB_HISTORY: "<:history:1585826244438528101>",
        }
        for tab, emoji in expected_others.items():
            button = next(x for x in view.children
                          if isinstance(x, wallet.InventoryTabButton)
                          and x.tab == tab)
            self.assertEqual(str(button.emoji), emoji, tab)
        view.stop()

    def test_brand_author_uses_the_agreed_author_word(self):
        interaction = SimpleNamespace(
            client=SimpleNamespace(user=SimpleNamespace(name="Nero")),
            user=SimpleNamespace(display_name="Shadow", name="Shadow"),
            guild_id=1)
        embed = discord.Embed()
        wallet._brand_inventory(embed, interaction, wallet.TAB_TITLES)
        self.assertEqual(embed.author.name, "Nero: \U0001d413\U0001d408\U0001d413\U0001d40b\U0001d404\U0001d412 Shadow")
        # The author line names the member, so it carries THEIR avatar. The
        # configured INVENTORY_AUTHOR_ICON is only the fallback (next test).
        self.assertEqual(
            embed.author.icon_url, wallet.INVENTORY_AUTHOR_ICON,
            "a member with no avatar URL must fall back to the configured icon")
        self.assertEqual(embed.color.value, wallet.INVENTORY_COLOR)
        # The footer is the branded line, exactly — never a page counter.
        self.assertEqual(embed.footer.text, wallet.INVENTORY_FOOTER_TEXT)
        self.assertEqual(embed.footer.icon_url, wallet.INVENTORY_FOOTER_ICON)

    def test_author_prefers_account_name_over_display_name(self):
        """Original _inventory_identity(): the account name wins."""
        interaction = SimpleNamespace(
            client=SimpleNamespace(user=SimpleNamespace(name="Nero",
                                                        display_name="NeroBot")),
            user=SimpleNamespace(name="shadow_account", display_name="✦ Shadow ✦"),
            guild_id=1)
        embed = discord.Embed()
        wallet._brand_inventory(embed, interaction, wallet.TAB_ITEMS)
        self.assertIn("shadow_account", embed.author.name)
        self.assertNotIn("✦ Shadow ✦", embed.author.name)
        # bot side likewise: account name first
        self.assertTrue(embed.author.name.startswith("Nero:"), embed.author.name)

    def test_brand_author_shows_the_invoking_members_avatar(self):
        """The Designer preview must show the caller's own avatar."""
        avatar = "https://cdn.discordapp.com/avatars/42/abc123.png"
        interaction = SimpleNamespace(
            client=SimpleNamespace(user=SimpleNamespace(name="Nero")),
            user=SimpleNamespace(name="Shadow", display_name="Shadow",
                                display_avatar=SimpleNamespace(url=avatar)),
            guild_id=1)
        embed = discord.Embed()
        wallet._brand_inventory(embed, interaction, wallet.TAB_TITLES)
        self.assertEqual(embed.author.icon_url, avatar)
        # The configured setting itself is untouched.
        self.assertNotEqual(wallet.INVENTORY_AUTHOR_ICON, avatar)

    def test_brand_author_falls_back_when_the_member_has_no_avatar(self):
        interaction = SimpleNamespace(
            client=SimpleNamespace(user=SimpleNamespace(name="Nero")),
            user=SimpleNamespace(name="Shadow", display_name="Shadow",
                                display_avatar=None),
            guild_id=1)
        embed = discord.Embed()
        wallet._brand_inventory(embed, interaction, wallet.TAB_TITLES)
        self.assertEqual(embed.author.icon_url, wallet.INVENTORY_AUTHOR_ICON)

    def test_brand_author_never_emits_a_non_http_avatar_url(self):
        interaction = SimpleNamespace(
            client=SimpleNamespace(user=SimpleNamespace(name="Nero")),
            user=SimpleNamespace(name="Shadow", display_name="Shadow",
                                display_avatar=SimpleNamespace(url="")),
            guild_id=1)
        embed = discord.Embed()
        wallet._brand_inventory(embed, interaction, wallet.TAB_TITLES)
        self.assertEqual(embed.author.icon_url, wallet.INVENTORY_AUTHOR_ICON)

    def test_deleted_custom_emoji_on_a_select_option_degrades(self):
        """A select keeps its options as plain data.

        Stripping only `view.children` left a deleted emoji sitting inside the
        option list, so the retry was rejected for exactly the same reason.
        """
        import asyncio as _asyncio

        refusal = discord.HTTPException(
            type("R", (), {"status": 400, "reason": "Bad Request"})(),
            {"code": 10014, "message": "Invalid emoji"})
        dead = "<:dead:1576417106386485358>"

        class _Response:
            def __init__(self):
                self.attempts = 0
                self.payload = None

            async def send_message(self, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise refusal
                self.payload = kwargs

        def _entry():
            return {"item_name": "Dead", "entry_key": "k1", "app_emoji": dead,
                    "rarity": "common", "item_type": "custom",
                    "quantity": 1, "metadata": {}}

        async def _run():
            response = _Response()
            view = wallet.InventoryView(1, 42, wallet.TAB_ITEMS, [],
                                        None, None, 0, 1)
            select = wallet.InventoryItemSelect(
                1, 42, wallet.TAB_ITEMS, [_entry()], None, None, 0)
            view.add_item(select)
            labels = [o.label for o in list(select.options)]
            values = [o.value for o in list(select.options)]
            await wallet._send_inventory_payload(
                SimpleNamespace(response=response),
                embed=discord.Embed(), view=view, first=True)
            return response, select, labels, values

        response, select, labels, values = _asyncio.run(_run())
        self.assertEqual(response.attempts, 2)
        self.assertIsNotNone(response.payload, "the panel was never delivered")
        options = list(select.options)
        self.assertTrue(options)
        self.assertTrue(all(o.emoji is None for o in options),
                        "the dead select-option emoji survived the retry")
        self.assertEqual([o.label for o in options], labels,
                         "labels were not preserved")
        self.assertEqual([o.value for o in options], values,
                         "values (and therefore callbacks) were not preserved")
        self.assertTrue(callable(select.callback))

    def test_unicode_emoji_is_not_stripped(self):
        """The fallback removes what Discord refused, not valid decoration."""
        view = wallet.InventoryView(1, 42, wallet.TAB_ITEMS, [],
                                    None, None, 0, 1)
        unicode_button = next(c for c in view.children
                              if isinstance(c, wallet.InventoryBackButton))
        self.assertEqual(str(unicode_button.emoji), "◀")
        wallet._strip_view_emoji(view)
        self.assertEqual(str(unicode_button.emoji), "◀",
                         "a unicode emoji was destroyed by the fallback")

    def test_deleted_custom_emoji_does_not_break_the_panel(self):
        """Discord rejects a well-formed token for a deleted emoji (10014).

        The panel must survive by dropping decoration, never by failing.
        """
        import asyncio as _asyncio

        refusal = discord.HTTPException(
            type("R", (), {"status": 400, "reason": "Bad Request"})(),
            {"code": 10014, "message": "Invalid emoji"})

        class _Response:
            def __init__(self):
                self.attempts = 0
                self.payload = None

            async def send_message(self, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise refusal
                self.payload = kwargs

        async def _run():
            response = _Response()
            view = wallet.InventoryView(1, 42, wallet.TAB_ITEMS, [],
                                        None, None, 0, 1)
            await wallet._send_inventory_payload(
                SimpleNamespace(response=response),
                embed=discord.Embed(), view=view, first=True)
            return response, view

        response, view = _asyncio.run(_run())
        self.assertEqual(response.attempts, 2)
        self.assertIsNotNone(response.payload)
        tabs = [c for c in view.children
                if isinstance(c, wallet.InventoryTabButton)]
        self.assertTrue(tabs)
        # Custom (id-bearing) glyphs are the only thing Discord can refuse, so
        # they are what gets dropped. A unicode glyph (the Back button's "◀")
        # always renders and is deliberately left alone — see
        # test_unicode_emoji_is_not_stripped.
        self.assertTrue(
            all(getattr(c.emoji, "id", None) is None for c in tabs),
            "an unusable custom glyph survived the retry")
        self.assertTrue(any(str(getattr(c, "emoji", None)) == "◀"
                            for c in view.children),
                        "valid unicode decoration was destroyed too")
        self.assertTrue(all(c.label for c in tabs), "labels survive")

    def test_panel_does_not_swallow_unrelated_discord_errors(self):
        """Only an emoji rejection may be retried; anything else propagates."""
        import asyncio as _asyncio

        failure = discord.HTTPException(
            type("R", (), {"status": 403, "reason": "Forbidden"})(),
            {"code": 50013, "message": "Missing Permissions"})

        class _Response:
            attempts = 0

            async def send_message(self, **kwargs):
                _Response.attempts += 1
                raise failure

        async def _run():
            view = wallet.InventoryView(1, 42, wallet.TAB_ITEMS, [],
                                        None, None, 0, 1)
            await wallet._send_inventory_payload(
                SimpleNamespace(response=_Response()),
                embed=discord.Embed(), view=view, first=True)

        with self.assertRaises(discord.HTTPException):
            _asyncio.run(_run())
        self.assertEqual(_Response.attempts, 1, "no blind retry on permissions")

    def test_list_names_are_capped_at_48_chars_with_an_ellipsis(self):
        long_name = "A" * 80
        embed = wallet.build_inventory_embed(
            wallet.TAB_ITEMS, [entry(long_name, "i:1")], None, None)
        row = embed.description
        self.assertNotIn(long_name, row)
        self.assertIn("…", row)
        # "> - {emoji} • ` {qty} ` • ` {name} `"
        cells = [c for c in row.split("`") if c.strip()]
        shown = cells[-2].strip()   # last inline-code cell is the notes
        self.assertEqual(len(shown), wallet.LIST_NAME_LIMIT)
        self.assertTrue(shown.endswith("…"), shown)

    def test_short_list_names_are_untouched_and_select_keeps_its_own_limit(self):
        embed = wallet.build_inventory_embed(
            wallet.TAB_ITEMS, [entry("Moon Ball", "i:1")], None, None)
        self.assertIn("` Moon Ball `", embed.description)

        long_name = "B" * 120
        view = wallet.InventoryView(1, 2, wallet.TAB_ITEMS,
                                    [entry(long_name, "i:1")], None, None, 0, 1)
        select = next(x for x in view.children
                      if isinstance(x, wallet.InventoryItemSelect))
        label = select.options[0].label
        self.assertEqual(len(label), 100)          # Discord's hard cap
        self.assertGreater(len(long_name), 100)    # proves it was capped
        self.assertNotIn("…", label)               # not the 48-char row rule
        view.stop()

    def test_panel_has_no_competing_title_or_extra_fields(self):
        """The agreed panel: author line, description, colour, footer only."""
        for tab in (wallet.TAB_ITEMS, wallet.TAB_COLORS, wallet.TAB_POTIONS,
                    wallet.TAB_TITLES):
            embed = wallet.build_inventory_embed(
                tab, [entry("Moon Ball", "i:1", rarity="epic")], None, None)
            self.assertIsNone(embed.title, tab)
            self.assertEqual(len(embed.fields), 0, tab)
            self.assertEqual(embed.color.value, wallet.INVENTORY_COLOR, tab)

    def test_every_row_uses_the_agreed_line_template(self):
        entries = [entry("Moon Ball", "i:1", rarity="epic", quantity=3)]
        embed = wallet.build_inventory_embed(wallet.TAB_ITEMS, entries, None, None)
        self.assertEqual(embed.description,
                         "> - 🟣 • ` 3 ` • ` Moon Ball ` • *Epic*")
        # A name carrying a backtick/newline cannot break out of the span.
        self.assertEqual(
            wallet._inventory_line("🎒", 3, "bad`name\nsecond line"),
            "> - 🎒 • ` 3 ` • ` bad'name second line `")
        # Inline code is literal: a backslash must not be doubled into a
        # visible "\\", and whitespace is collapsed.
        self.assertEqual(
            wallet._inventory_line("🎒", 1, "  a\\b\t c "),
            "> - 🎒 • ` 1 ` • ` a\\b c `")

    def test_standard_list_tabs_have_no_thumbnail(self):
        """Items / Colors / Potions / Titles carry no thumbnail.

        Regression: the original implementation (dbf772f / 016186f) only set
        a thumbnail on the item-detail and drop-confirm views; the four list
        tabs are author line + description + colour + footer. An entry with a
        perfectly good http icon URL must not leak into the panel.
        """
        with_icon = entry("Sunglasses", "i:1", rarity="rare",
                          icon_url="https://cdn.example.com/sunglasses.png")
        with_icon["app_emoji"] = "<:shades:1562903222086279178>"
        cases = {
            wallet.TAB_ITEMS: [with_icon],
            wallet.TAB_COLORS: [dict(with_icon, category="colors",
                                    item_type="role", metadata={"role_id": 4242})],
            wallet.TAB_POTIONS: [dict(with_icon, item_type="potion",
                                      metadata={"effect": "xp_boost",
                                                "multiplier": 2,
                                                "duration_hours": 1})],
            wallet.TAB_TITLES: [dict(with_icon, item_type="title")],
        }
        for tab, entries in cases.items():
            embed = wallet.build_inventory_embed(tab, entries, None, None)
            self.assertIsNone(embed.thumbnail.url if embed.thumbnail else None, tab)
            self.assertIsNone(embed.to_dict().get("thumbnail"), tab)
        # The item-detail view keeps its featured image — out of scope here.
        detail = wallet.build_item_embed(SimpleNamespace(get_role=lambda _r: None),
                                         wallet.TAB_ITEMS, with_icon, False)
        self.assertIsNotNone(detail.thumbnail.url)

    def test_currency_balances_are_rows_not_a_field(self):
        rows = [{"emoji": "<:silver:111>", "name": "Silvers", "quantity": 11024},
                {"emoji": "<:pearl:222>", "name": "Pearls", "quantity": 399}]
        embed = wallet.build_inventory_embed(
            wallet.TAB_ITEMS, [entry("Moon Ball", "i:1")], None, None,
            currency_rows=rows)
        self.assertEqual(len(embed.fields), 0)
        self.assertIn("> - <:silver:111> • ` 11,024 ` • ` Silvers `",
                      embed.description)
        self.assertIn("> - <:pearl:222> • ` 399 ` • ` Pearls `", embed.description)
        # Balances belong to the Items view only.
        other = wallet.build_inventory_embed(
            wallet.TAB_POTIONS, [], None, None, currency_rows=rows)
        self.assertNotIn("Silvers", other.description or "")

    def test_items_embed_backticks_name_and_prepared_emoji(self):
        entries = [entry("Moon Ball", "i:1", rarity="epic",
                         app_emoji="<:moon:1562903222086279178>")]
        embed = wallet.build_inventory_embed(wallet.TAB_ITEMS, entries, None, None)
        self.assertIn("<:moon:1562903222086279178>", embed.description)
        self.assertIn("` Moon Ball `", embed.description)
        self.assertIn("*Epic*", embed.description)

    def test_items_embed_timed_entry_shows_remaining_time(self):
        entries = [entry("Temporary Cape", "h:2", timed=True, item_type="temp_role")]
        embed = wallet.build_inventory_embed(wallet.TAB_ITEMS, entries, None, None)
        self.assertIn("expires <t:", embed.description)
        self.assertIn("<t:2051222400:R>", embed.description)
        self.assertIn("` Temporary Cape `", embed.description)

    def test_potion_rows_show_effect_and_setup_needed(self):
        good = entry("XP Elixir", "i:3", item_type="potion", quantity=2,
                     metadata={"effect": "xp_boost", "multiplier": 2,
                               "duration_hours": 6},
                     rarity="rare")
        bad = entry("Broken Potion", "i:4", item_type="potion",
                    metadata={"effect": "xp_boost"}, rarity="common")
        embed = wallet.build_inventory_embed(wallet.TAB_POTIONS, [good, bad], None, None)
        self.assertIn("2× XP for 6h", embed.description)
        self.assertIn("Setup needed", embed.description)
        self.assertIn("` 2 `", embed.description)

    def test_titles_embed_marks_equipped(self):
        entries = [entry("The Silent One", "i:5", item_type="title", rarity="mythical"),
                   entry("Early Adopter", "i:6", item_type="title", rarity="rare")]
        embed = wallet.build_inventory_embed(wallet.TAB_TITLES, entries, None,
                                             "The Silent One")
        lines = embed.description.splitlines()
        silent = next(l for l in lines if "The Silent One" in l)
        adopter = next(l for l in lines if "Early Adopter" in l)
        self.assertIn("✅ Equipped", silent)
        self.assertNotIn("✅ Equipped", adopter)

    def test_colors_rows_render_a_real_role_mention(self):
        """Colors are worn Discord roles: the row shows a `<@&id>` pill, not
        the role's display name, so the member sees the colour itself."""
        crimson = entry("Crimson Tide", "i:7", item_type="role",
                        category="colors", rarity="rare")
        crimson["metadata"] = {"category": "colors", "role_id": 4242}
        timed = entry("Ocean Blue", "h:8", item_type="temp_role", timed=True,
                      category="colors")
        timed["metadata"] = {"category": "colors", "role_id": 4343}
        embed = wallet.build_inventory_embed(wallet.TAB_COLORS, [crimson, timed],
                                             "h:8", None)
        lines = embed.description.splitlines()
        self.assertEqual("> - 🔵 • ` 1 ` • <@&4242> • *Rare*", lines[0])
        self.assertEqual(
            "> - ⚪ • ` 1 ` • <@&4343> • *✅ Equipped* · *Common* · expires <t:2051222400:R>",
            lines[1])
        # No invented guidance line: the list IS the panel.
        self.assertFalse(any(l.startswith("-#") for l in lines))

    def test_equipped_embed_shows_slots_and_nothing_when_empty(self):
        empty = wallet.build_inventory_embed(wallet.TAB_EQUIPPED, [], None, None,
                                             slots={"role": None, "title": None})
        self.assertIn("Nothing equipped", empty.description)

        entries = [entry("Sunglasses", "i:9", item_type="role", rarity="rare"),
                   entry("The Silent One", "i:10", item_type="title", rarity="epic")]
        slots = {
            "role": {"name": "Sunglasses", "emoji": "<:shades:1562903222086279178>",
                     "rarity": "rare", "expires": None, "timed": False,
                     "mention": "<@&12345>"},
            "title": {"name": "The Silent One", "emoji": "🏷️",
                      "rarity": "epic", "expires": None, "timed": False,
                      "mention": None},
        }
        embed = wallet.build_inventory_embed(wallet.TAB_EQUIPPED, entries,
                                             "Sunglasses", "The Silent One",
                                             slots=slots)
        # The Equipped view uses the SAME description-row panel shape as the
        # other five tabs: no fields, no thumbnail (Akuroi's review).
        self.assertEqual([f.name for f in embed.fields], [])
        self.assertIsNone(embed.thumbnail.url)
        rows = [l for l in embed.description.splitlines() if l.startswith("> - ")]
        self.assertEqual(len(rows), 2, embed.description)
        self.assertIn("**Role**", rows[0])
        self.assertIn("` Sunglasses `", rows[0])
        self.assertIn("<@&12345>", rows[0])
        self.assertIn("<:shades:1562903222086279178>", rows[0])
        self.assertIn("*Rare*", rows[0])
        self.assertIn("**Title**", rows[1])
        self.assertIn("` The Silent One `", rows[1])
        self.assertIn("*Epic*", rows[1])

    def test_equipped_rows_keep_fallback_glyph_expiry_and_empty_slot(self):
        slots = {
            "role": {"name": "Sunglasses", "emoji": None,
                     "rarity": "legendary", "expires": datetime(2035, 1, 1, tzinfo=timezone.utc),
                     "timed": True, "mention": None},
            "title": None,
        }
        embed = wallet.build_inventory_embed(wallet.TAB_EQUIPPED, [], None, None,
                                             slots=slots)
        self.assertEqual([f.name for f in embed.fields], [])
        self.assertIsNone(embed.thumbnail.url)
        rows = [l for l in embed.description.splitlines() if l.startswith("> - ")]
        self.assertEqual(len(rows), 2, embed.description)
        # no prepared emoji -> the rarity glyph is the visual anchor
        self.assertIn(wallet.RARITY_GLYPH["legendary"], rows[0])
        # relative, not absolute, expiry
        self.assertIn("<t:", rows[0])
        self.assertIn(":R>", rows[0])
        # an empty slot still renders as a row instead of a blank field
        self.assertIn("**Title**", rows[1])
        self.assertIn("Nothing equipped", rows[1])

    def test_equipped_never_lists_the_rest_of_the_collection(self):
        """Only the worn Role and Title appear — never the owned inventory."""
        owned = [entry("Sunglasses", "i:9", item_type="role", rarity="rare"),
                 entry("Unworn Cape", "i:10", item_type="role", rarity="epic"),
                 entry("The Silent One", "i:11", item_type="title", rarity="epic"),
                 entry("Another Title", "i:12", item_type="title", rarity="rare")]
        slots = {
            "role": {"name": "Sunglasses", "emoji": None, "rarity": "rare",
                     "expires": None, "timed": False, "mention": None},
            "title": {"name": "The Silent One", "emoji": None, "rarity": "epic",
                      "expires": None, "timed": False, "mention": None},
        }
        embed = wallet.build_inventory_embed(wallet.TAB_EQUIPPED, owned,
                                             "Sunglasses", "The Silent One",
                                             slots=slots)
        self.assertNotIn("Unworn Cape", embed.description)
        self.assertNotIn("Another Title", embed.description)
        rows = [l for l in embed.description.splitlines() if l.startswith("> - ")]
        self.assertEqual(len(rows), 2, embed.description)

    def test_select_options_carry_product_emoji_and_clean_description(self):
        entries = [entry("Moon Ball", "i:11", rarity="epic", quantity=3,
                         app_emoji="<:moon:1562903222086279178>"),
                   entry("Temporary Cape", "h:12", item_type="temp_role",
                         timed=True, rarity="rare")]
        select = wallet.InventoryItemSelect(1, 2, wallet.TAB_ITEMS, entries,
                                            None, None, page=0)
        moon, cape = select.options
        self.assertIsNotNone(moon.emoji)
        self.assertEqual(str(moon.emoji), "<:moon:1562903222086279178>")
        self.assertIn("×3", moon.description)
        self.assertIn("Permanent", moon.description)
        self.assertIn("until 2035-01-01", cape.description)
        self.assertIsNone(cape.emoji)  # never prepared -> no fake stand-in

    def test_potion_select_shows_quantity(self):
        entries = [entry("XP Elixir", "i:13", item_type="potion", quantity=5,
                         metadata={"effect": "xp_boost", "multiplier": 2,
                                   "duration_hours": 1})]
        select = wallet.InventoryItemSelect(1, 2, wallet.TAB_POTIONS, entries,
                                            None, None, page=0)
        self.assertIn("×5", select.options[0].description)

    def test_history_embed_renders_recorded_events(self):
        events = [
            {"event_type": "acquired", "item_name": "Moon Ball", "item_type": "custom",
             "quantity": 1, "source": "shop", "related_user_id": None,
             "created_at": "2026-10-01 12:00:00"},
            {"event_type": "used", "item_name": "XP Elixir", "item_type": "potion",
             "quantity": 2, "source": "potion", "related_user_id": None,
             "created_at": "2026-10-02 12:00:00"},
            {"event_type": "something_new", "item_name": "Thing", "item_type": None,
             "quantity": 1, "source": None, "related_user_id": None,
             "created_at": "2026-10-03 12:00:00"},
        ]
        embed = wallet.build_history_embed(events, "2026-09-01 00:00:00")
        self.assertIn("📥", embed.description)   # acquired
        self.assertIn("🧪", embed.description)   # used
        self.assertIn("•", embed.description)    # unknown -> neutral bullet
        self.assertIn("<t:", embed.description)  # relative Discord timestamps
        self.assertIn("`Moon Ball`", embed.description)
        self.assertIn("**×2**", embed.description)

    def test_history_embed_empty_state(self):
        embed = wallet.build_history_embed([], None)
        self.assertIsNone(embed.title)
        self.assertTrue(embed.description.startswith(
            "No recorded inventory activity yet."))
        # An absent start row is reported as absent, never invented.
        self.assertIn("recording start not recorded", embed.description)

    def test_history_coverage_note_states_the_recorded_start(self):
        embed = wallet.build_history_embed([], "2026-09-01 00:00:00")
        self.assertIn("-# Partial coverage · recording started "
                      "2026-09-01 00:00:00 UTC", embed.description)
        self.assertNotIn("unknown", embed.description)


class FooterContractTests(unittest.IsolatedAsyncioTestCase):
    """The agreed footer is the branded line — no page counter, no note."""

    async def test_paged_tab_keeps_the_agreed_footer_verbatim(self):
        response = SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock())
        interaction = SimpleNamespace(
            response=response, message=object(),
            user=SimpleNamespace(id=2, display_name="Shadow", name="Shadow"),
            client=SimpleNamespace(user=SimpleNamespace(name="Nilive")))
        items = [entry(f"Item {n:02}", f"i:{n+1}") for n in range(31)]
        with patch.object(wallet, "get_inventory_entries", AsyncMock(return_value=items)), \
             patch.object(wallet, "cleanup_unowned_title", AsyncMock()), \
             patch.object(wallet, "_decorate", AsyncMock(side_effect=lambda gid, e, **kwargs: e)), \
             patch.object(wallet, "_attach_prepared_app_emojis", AsyncMock()), \
             patch.object(wallet, "get_currency_config", AsyncMock(
                 return_value={"coins": {"name": "Coins", "emoji": "🪙"},
                               "diamonds": {"name": "Diamonds", "emoji": "💎"}})), \
             patch.object(wallet, "get_balance", AsyncMock(return_value=0)), \
             patch.object(wallet, "get_equipped", AsyncMock(return_value=None)), \
             patch.object(wallet, "get_equipped_title", AsyncMock(return_value=None)):
            await wallet.open_inventory_panel(interaction, 1, 2, wallet.TAB_ITEMS, page=1)
            embed = response.edit_message.await_args.kwargs["embed"]
            self.assertEqual(embed.footer.text, wallet.INVENTORY_FOOTER_TEXT)
            self.assertNotIn("Page", embed.footer.text)

    async def test_history_tab_keeps_the_agreed_footer_verbatim(self):
        """It knows the recording start, and still does not put it in the footer."""
        response = SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock())
        interaction = SimpleNamespace(
            response=response, message=object(),
            user=SimpleNamespace(id=2, display_name="Shadow", name="Shadow"),
            client=SimpleNamespace(user=SimpleNamespace(name="Nilive")))
        with patch("utils.inventory_activity.count_activity", AsyncMock(return_value=40)), \
             patch("utils.inventory_activity.get_activity_page", AsyncMock(return_value=[])), \
             patch("utils.inventory_activity.get_activity_start",
                   AsyncMock(return_value="2026-10-01 00:00:00")):
            await wallet.open_inventory_panel(interaction, 1, 2, wallet.TAB_HISTORY, page=1)
            embed = response.edit_message.await_args.kwargs["embed"]
            self.assertEqual(embed.footer.text, wallet.INVENTORY_FOOTER_TEXT)
            self.assertNotIn("Page", embed.footer.text)
            self.assertNotIn("Recording started", embed.footer.text)
            # ...but the coverage statement is still told, as a description
            # footnote, and it states the recorded start rather than a guess.
            self.assertIn("-# Partial coverage · recording started "
                          "2026-10-01 00:00:00 UTC", embed.description)


class ComponentBehaviourTests(unittest.IsolatedAsyncioTestCase):
    async def test_back_to_wallet_calls_hub(self):
        view = wallet.InventoryView(1, 2, wallet.TAB_ITEMS, [], None, None)
        back = next(x for x in view.children
                    if isinstance(x, wallet.InventoryBackButton))
        interaction = SimpleNamespace()
        with patch.object(wallet, "render_hub", AsyncMock()) as hub:
            await back.callback(interaction)
            hub.assert_awaited_once_with(interaction, 1, 2)
        view.stop()

    async def test_category_button_switches_tab_via_open_inventory_panel(self):
        view = wallet.InventoryView(1, 2, wallet.TAB_ITEMS, [], None, None)
        potions = next(x for x in view.children
                       if isinstance(x, wallet.InventoryTabButton)
                       and x.tab == wallet.TAB_POTIONS)
        interaction = SimpleNamespace()
        with patch.object(wallet, "open_inventory_panel", AsyncMock()) as opened:
            await potions.callback(interaction)
            opened.assert_awaited_once_with(
                interaction, 1, 2, wallet.TAB_POTIONS)
        view.stop()

    async def test_owner_guard_blocks_stranger(self):
        view = wallet.InventoryView(1, 2, wallet.TAB_ITEMS, [], None, None)
        response = SimpleNamespace(send_message=AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=999), guild_id=1, response=response)
        allowed = await view.interaction_check(interaction)
        self.assertFalse(allowed)
        response.send_message.assert_awaited_once()
        view.stop()

    async def test_item_panel_actions_are_equip_and_back_only(self):
        item = entry("Temporary Cape", "h:20", item_type="temp_role", timed=True)
        view = wallet.ItemPanelView(1, 2, wallet.TAB_ITEMS, item, False)
        self.assertEqual([x.label for x in view.children], ["Equip", "Back"])
        view.stop()

    async def test_equipped_view_shows_actual_equip_only(self):
        """Entries reaching the Equipped view are exactly what is worn."""
        items = [entry("Sunglasses", "i:1", item_type="role"),
                 entry("Other Role", "i:2", item_type="role")]
        slots = wallet._equipped_slots(
            items,
            {"item_name": "Sunglasses", "role_id": 12345,
             "equipped_at": "2026-10-01 00:00:00", "entry_key": "i:1"},
            None)
        self.assertEqual(slots["role"]["name"], "Sunglasses")
        self.assertEqual(slots["role"]["mention"], "<@&12345>")
        self.assertIsNone(slots["title"])


class SlashCommandWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_inventory_command_delegates_to_shared_panel(self):
        """`/inventory` and Wallet → Inventory are the SAME renderer."""
        from cogs import shop as shop_cog
        shop = shop_cog.Shop.__new__(shop_cog.Shop)  # bypass __init__ (needs bot)
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=7), user=SimpleNamespace(id=42))
        with patch.object(wallet, "open_inventory_panel",
                          AsyncMock()) as opened:
            await shop_cog.Shop.inventory.callback(shop, interaction)
            opened.assert_awaited_once_with(
                interaction, 7, 42, wallet.TAB_ITEMS, first=True)


if __name__ == "__main__":
    unittest.main()
