"""M1 regression: a Prestige-typed inventory row must never be tradeable.

Before this fix, utils.trade_engine._trade_item_conflict had no check for
item_type == "prestige" at all (only "temp_role" was blocked), so a Prestige
tier or Prestige VI row could be traded away like any plain item. Run
directly: python scripts/test_prestige_trade_block.py
"""
import asyncio
import json
import unittest
from types import SimpleNamespace

from phase1_support import GUILD, USER, execute, reset_database, rows, seed_member

import utils.trade_engine as trade_engine

OTHER_USER = USER + 1


class PrestigeTradeBlockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()
        seed_member(user=OTHER_USER)
        execute(
            "INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
            "quantity,metadata) VALUES (?,?,?,?,1,?)",
            (GUILD, USER, "Prestige VI", "prestige",
             json.dumps({"prestige_tier": 6, "equipped": False})),
        )

    async def test_prestige_item_cannot_be_traded(self):
        async with trade_engine.aiosqlite.connect(trade_engine.DB_PATH) as db:
            reason = await trade_engine._trade_item_conflict(
                db, GUILD, USER, OTHER_USER, {"Prestige VI": 1})
        self.assertIsNotNone(reason, "Prestige item was allowed into a trade")
        self.assertIn("Prestige", reason)
        self.assertIn("cannot be traded", reason)

    async def test_non_prestige_item_is_unaffected(self):
        execute(
            "INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
            "quantity,metadata) VALUES (?,?,?,?,1,?)",
            (GUILD, USER, "Plain Trinket", "custom", "{}"),
        )
        async with trade_engine.aiosqlite.connect(trade_engine.DB_PATH) as db:
            reason = await trade_engine._trade_item_conflict(
                db, GUILD, USER, OTHER_USER, {"Plain Trinket": 1})
    async def test_metadata_identified_prestige_record_is_also_blocked(self):
        """M1 defense-in-depth: a mistyped/legacy row (item_type="item" or
        "custom") whose metadata still carries a valid prestige_tier must be
        blocked exactly like a correctly-typed "prestige" row."""
        for bad_type in ("item", "custom"):
            with self.subTest(item_type=bad_type):
                execute("DELETE FROM inventory_items WHERE item_name=?", ("Mislabeled VI",))
                execute(
                    "INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,"
                    "quantity,metadata) VALUES (?,?,?,?,1,?)",
                    (GUILD, USER, "Mislabeled VI", bad_type,
                     json.dumps({"prestige_tier": 6, "equipped": False})),
                )
                async with trade_engine.aiosqlite.connect(trade_engine.DB_PATH) as db:
                    reason = await trade_engine._trade_item_conflict(
                        db, GUILD, USER, OTHER_USER, {"Mislabeled VI": 1})
                self.assertIsNotNone(
                    reason, f"metadata-identified Prestige row with item_type={bad_type!r} "
                    "was allowed into a trade")
                self.assertIn("Prestige", reason)

    async def test_blocked_through_the_full_picker_entry_path(self):
        """Exercises ItemPickerSelect -> ItemQuantityModal -> execute_trade,
        i.e. the default UI path a player actually clicks through, not just
        a direct call to the conflict checker."""
        import cogs.trade as trade_ui

        view = _fake_trade_view()
        modal = trade_ui.ItemQuantityModal(view, "Prestige VI", 1)
        modal.quantity._value = "1"
        interaction = _fake_interaction(USER)
        await modal.on_submit(interaction)
        self.assertEqual(view.session.offers[USER]["items"], {"Prestige VI": 1})

        result = await trade_engine.execute_trade(
            GUILD, USER, view.session.offers[USER], OTHER_USER, {"coins": 1}, reason="test")
        self.assertFalse(result["success"])
        self.assertIn("Prestige", result["error"])
        self.assertEqual(
            rows("SELECT user_id FROM inventory_items WHERE item_name='Prestige VI'")[0][0],
            USER, "prestige item moved despite a rejected trade")

    async def test_blocked_through_the_fallback_modal_entry_path(self):
        """AddItemModal is the manual-entry fallback (>25 distinct items, or
        typed by name) — it must funnel into the same server-side gate as
        the picker, since it does no item_type filtering of its own."""
        import cogs.trade as trade_ui

        view = _fake_trade_view()
        modal = trade_ui.AddItemModal(view)
        modal.item_name._value = "Prestige VI"
        modal.quantity._value = "1"
        interaction = _fake_interaction(USER)
        await modal.on_submit(interaction)
        self.assertEqual(view.session.offers[USER]["items"], {"Prestige VI": 1})

        result = await trade_engine.execute_trade(
            GUILD, USER, view.session.offers[USER], OTHER_USER, {"coins": 1}, reason="test")
        self.assertFalse(result["success"])
        self.assertIn("Prestige", result["error"])


def _fake_interaction(user_id):
    from unittest.mock import AsyncMock
    response = SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock())
    return SimpleNamespace(user=SimpleNamespace(id=user_id), response=response,
                           followup=SimpleNamespace(send=AsyncMock()))


def _fake_trade_view():
    """Minimal stand-in exposing exactly what ItemQuantityModal/AddItemModal
    .on_submit touch: _acknowledge() and session.offers[user]["items"]."""
    from unittest.mock import AsyncMock
    session = SimpleNamespace(
        guild_id=GUILD, offers={USER: {"items": {}}, OTHER_USER: {"items": {}}},
        reset_ready=lambda: None)
    view = SimpleNamespace(session=session, _acknowledge=AsyncMock(return_value=True))

    async def refresh_public_trade(interaction, mutate=None):
        if mutate:
            mutate()
    view.refresh_public_trade = refresh_public_trade
    return view


if __name__ == "__main__":
    unittest.main()
