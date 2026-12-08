#!/usr/bin/env python3
"""Security regressions for Design-gated purchase confirmation.

The published message id selects the Publication and its current saved Design;
component values remain the legacy ``shop_buy_<id>`` handles. These tests use a
scratch database and never contact Discord.

Run: python3 scripts/test_shop_purchase_confirmation.py
"""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import phase1_support as support  # noqa: E402
from phase1_support import (  # noqa: E402
    GUILD, USER, execute, mutation_snapshot, reset_database, seed_member,
)

from cogs.shop import (  # noqa: E402
    PrestigeConfirmView, PurchaseConfirmView, _compensate_failed_purchase,
    _edit_prestige_response, _process_purchase, process_purchase,
)


def seed_product(name="Confirmed item", kind="custom", price=250, tier=None,
                 guild=GUILD, diamonds=None, *, option_of_id=None, enabled=1,
                 required_level=None, required_role_id=None):
    return execute(
        "INSERT INTO shop_items (guild_id,name,type,price,enabled,price_diamonds,"
        "prestige_tier,max_stock,current_stock,option_of_id,required_level,"
        "required_role_id) VALUES (?,?,?,?,?,?,?,10,10,?,?,?)",
        (guild, name, kind, price, enabled, diamonds, tier, option_of_id,
         required_level, required_role_id))


def seed_design(product_id, *, flag=True, message_id=1001, guild=GUILD,
                entries=None, roster=None, status="published"):
    action = {"kind": "buttons", "entries": entries or [{"product_id": product_id}]}
    if flag is not None:
        action["require_confirmation"] = flag
    design = {
        "presentation": {"mode": "frame", "content": "Shop", "embeds": []},
        "products": roster or [product_id],
        "action": action,
    }
    design_id = execute(
        "INSERT INTO shop_designs (guild_id,name,design_json) VALUES (?,?,?)",
        (guild, "Confirmation design", json.dumps(design)))
    execute(
        "INSERT INTO shop_publications (guild_id,design_id,channel_id,message_id,status) "
        "VALUES (?,?,?,?,?)", (guild, design_id, 2001, message_id, status))
    return design_id


def update_design_flag(design_id, flag):
    raw = support.rows("SELECT design_json FROM shop_designs WHERE id=?", (design_id,))[0][0]
    design = json.loads(raw)
    if flag is None:
        design["action"].pop("require_confirmation", None)
    else:
        design["action"]["require_confirmation"] = flag
    execute("UPDATE shop_designs SET design_json=? WHERE id=?",
            (json.dumps(design), design_id))


def click(message_id=None, *, user=USER, guild=GUILD, channel_id=2001):
    interaction = support.interaction(user=user, guild=guild)
    interaction.channel_id = channel_id
    if message_id is not None:
        interaction.message = SimpleNamespace(id=message_id)
    response_state = {"done": False}

    async def defer(*_args, **_kwargs):
        response_state["done"] = True

    async def send_message(*_args, **_kwargs):
        response_state["done"] = True

    async def edit_message(*_args, **_kwargs):
        response_state["done"] = True

    async def edit_original_response(*_args, **_kwargs):
        response_state["done"] = True

    interaction.response.defer = AsyncMock(side_effect=defer)
    interaction.response.is_done = lambda: response_state["done"]
    interaction.response.send_message = AsyncMock(side_effect=send_message)
    interaction.response.edit_message = AsyncMock(side_effect=edit_message)
    interaction.edit_original_response = AsyncMock(side_effect=edit_original_response)
    interaction.original_response = AsyncMock(
        return_value=SimpleNamespace(id=990000 + int(message_id or 0), edit=AsyncMock()))
    return interaction


def confirm_click(view, *, user=USER, guild=GUILD, message_id=None, channel_id=2001):
    return click(message_id or getattr(view.message, "id", None), user=user,
                 guild=guild, channel_id=channel_id)


class PurchaseConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        seed_member()

    async def offer(self, interaction, product_id):
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            result = await process_purchase(interaction, product_id)
        self.assertIsNone(result)
        executor.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertIs(kwargs["ephemeral"], True)
        self.assertIsInstance(kwargs["view"], PurchaseConfirmView)
        return kwargs["view"], kwargs["embed"]

    async def test_confirm_gates_the_canonical_executor_exactly_once(self):
        product_id = seed_product()
        seed_design(product_id, message_id=101)
        view, embed = await self.offer(click(101), product_id)
        self.assertIn("Confirmed item", embed.description)
        self.assertIn("250", embed.description)
        self.assertIn("Nothing has been charged", embed.description)

        confirmed_click = confirm_click(view)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock,
                   return_value="purchased") as executor:
            await view.confirm.callback(confirmed_click)
            executor.assert_awaited_once_with(
                confirmed_click, product_id, confirmed=True,
                expected_terms=view.terms)
            await view.confirm.callback(confirmed_click)
            self.assertEqual(executor.await_count, 1)

    async def test_concurrent_confirm_callbacks_invoke_executor_once(self):
        product_id = seed_product()
        seed_design(product_id, message_id=102)
        view, _ = await self.offer(click(102), product_id)
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_executor(*_args, **_kwargs):
            started.set()
            await release.wait()
            return "purchased"

        with patch("cogs.shop._process_purchase", new_callable=AsyncMock,
                   side_effect=blocking_executor) as executor:
            first = asyncio.create_task(view.confirm.callback(confirm_click(view)))
            second = asyncio.create_task(view.confirm.callback(confirm_click(view)))
            await asyncio.wait_for(started.wait(), timeout=2)
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)
            self.assertEqual(executor.await_count, 1)

    async def test_concurrent_real_paid_purchase_charges_and_rewards_once(self):
        product_id = seed_product(price=250)
        seed_design(product_id, message_id=103)
        view, _ = await self.offer(click(103), product_id)

        await asyncio.gather(
            view.confirm.callback(confirm_click(view)),
            view.confirm.callback(confirm_click(view)))

        self.assertEqual(support.rows("SELECT balance FROM economy"), [(8750,)])
        self.assertEqual(
            [(row[0],) for row in support.rows("SELECT item_name FROM inventory_items")],
            [("Confirmed item",)])
        self.assertEqual(
            support.rows("SELECT current_stock FROM shop_items WHERE id=?", (product_id,)),
            [(9,)])
        self.assertEqual(support.rows("SELECT COUNT(*) FROM purchase_history"), [(1,)])
        self.assertEqual(support.rows("SELECT COUNT(*) FROM transaction_ledger"), [(1,)])
        self.assertEqual(
            support.rows("SELECT COUNT(*) FROM shop_purchase_operations WHERE status='delivered'"),
            [(1,)])

    async def test_price_change_requires_a_fresh_confirmation(self):
        product_id = seed_product(price=250)
        seed_design(product_id, message_id=104)
        old_view, _ = await self.offer(click(104), product_id)
        execute("UPDATE shop_items SET price=300 WHERE id=?", (product_id,))
        before = mutation_snapshot()

        confirmed = confirm_click(old_view)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await old_view.confirm.callback(confirmed)
            executor.assert_not_awaited()
        message = confirmed.response.edit_message.await_args.kwargs["content"]
        self.assertIn("price", message.lower())
        self.assertIn("Nothing was charged", message)
        self.assertEqual(mutation_snapshot(), before)

        new_view, embed = await self.offer(click(104), product_id)
        self.assertIn("300", embed.description)
        confirmed = confirm_click(new_view)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await new_view.confirm.callback(confirmed)
            executor.assert_awaited_once()
            self.assertEqual(executor.await_args.kwargs["expected_terms"][1], 300)

    async def test_canonical_executor_rechecks_approved_terms_at_load(self):
        product_id = seed_product(price=250)
        seed_design(product_id, message_id=115)
        view, _ = await self.offer(click(115), product_id)
        execute("UPDATE shop_items SET price=300 WHERE id=?", (product_id,))
        before = mutation_snapshot()
        confirmed = confirm_click(view)
        await _process_purchase(
            confirmed, product_id, confirmed=True, expected_terms=view.terms)
        self.assertEqual(mutation_snapshot(), before)
        self.assertIn("price or purchase details changed",
                      confirmed.response.send_message.await_args.args[0])

    async def test_deleted_or_disabled_product_cannot_use_stale_confirmation(self):
        for mode in ("deleted", "disabled"):
            with self.subTest(mode=mode):
                await reset_database()
                seed_member()
                product_id = seed_product()
                seed_design(product_id, message_id=105)
                view, _ = await self.offer(click(105), product_id)
                if mode == "deleted":
                    execute("DELETE FROM shop_items WHERE id=?", (product_id,))
                else:
                    execute("UPDATE shop_items SET enabled=0 WHERE id=?", (product_id,))
                before = mutation_snapshot()
                confirmed = confirm_click(view)
                with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
                    await view.confirm.callback(confirmed)
                    executor.assert_not_awaited()
                self.assertIn("no longer available",
                              confirmed.response.edit_message.await_args.kwargs["content"])
                self.assertEqual(mutation_snapshot(), before)

    async def test_child_option_parent_relationship_is_revalidated(self):
        root_id = seed_product("Root", kind="color", price=0)
        child_id = seed_product("Child", kind="color", price=100, option_of_id=root_id)
        seed_design(child_id, entries=[{"product_id": child_id}], roster=[root_id],
                    message_id=106)
        view, _ = await self.offer(click(106), child_id)
        execute("UPDATE shop_items SET enabled=0 WHERE id=?", (root_id,))
        before = mutation_snapshot()
        confirmed = confirm_click(view)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await view.confirm.callback(confirmed)
            executor.assert_not_awaited()
        self.assertIn("option is no longer available",
                      confirmed.response.edit_message.await_args.kwargs["content"])
        self.assertEqual(mutation_snapshot(), before)

    async def test_forged_component_value_cannot_bypass_confirmation(self):
        allowed_id = seed_product("Allowed")
        forged_id = seed_product("Forged")
        seed_design(allowed_id, message_id=107)
        forged_click = click(107)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(forged_click, forged_id)
            executor.assert_not_awaited()
        forged_call = forged_click.response.send_message.await_args
        self.assertIn("not part of the published Shop design",
                      forged_call.kwargs.get("content") or forged_call.args[0])

    async def test_root_entry_outside_saved_roster_is_rejected(self):
        product_id = seed_product("Outside roster")
        other_id = seed_product("Rostered product")
        design_id = seed_design(product_id, message_id=116)
        raw = support.rows(
            "SELECT design_json FROM shop_designs WHERE id=?", (design_id,))[0][0]
        design = json.loads(raw)
        design["products"] = [other_id]
        execute("UPDATE shop_designs SET design_json=? WHERE id=?",
                (json.dumps(design), design_id))
        before = mutation_snapshot()
        interaction = click(116)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(interaction, product_id)
            executor.assert_not_awaited()
        self.assertIn("not part of the published Shop design",
                      interaction.response.send_message.await_args.args[0])
        self.assertEqual(mutation_snapshot(), before)

    async def test_roster_removal_invalidates_pending_confirmation(self):
        product_id = seed_product()
        design_id = seed_design(product_id, message_id=117)
        view, _ = await self.offer(click(117), product_id)
        raw = support.rows(
            "SELECT design_json FROM shop_designs WHERE id=?", (design_id,))[0][0]
        design = json.loads(raw)
        design["products"] = []
        execute("UPDATE shop_designs SET design_json=? WHERE id=?",
                (json.dumps(design), design_id))
        before = mutation_snapshot()
        confirmed = confirm_click(view)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await view.confirm.callback(confirmed)
            executor.assert_not_awaited()
        self.assertIn("not part of the published Shop design",
                      confirmed.response.edit_message.await_args.kwargs["content"])
        self.assertEqual(mutation_snapshot(), before)

    async def test_invalid_saved_confirmation_flag_fails_closed(self):
        product_id = seed_product()
        design_id = seed_design(product_id, message_id=118)
        view, _ = await self.offer(click(118), product_id)
        update_design_flag(design_id, "true")
        before = mutation_snapshot()
        fresh = click(118)
        confirmed = confirm_click(view)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(fresh, product_id)
            await view.confirm.callback(confirmed)
            executor.assert_not_awaited()
        self.assertIn("invalid confirmation setting",
                      fresh.response.send_message.await_args.args[0])
        self.assertIn("invalid confirmation setting",
                      confirmed.response.edit_message.await_args.kwargs["content"])
        self.assertEqual(mutation_snapshot(), before)

    async def test_confirmation_is_bound_to_buyer_guild_message_and_channel(self):
        product_id = seed_product()
        seed_design(product_id, message_id=108)
        view, _ = await self.offer(click(108), product_id)
        rejected = [
            confirm_click(view, user=USER + 1),
            confirm_click(view, guild=GUILD + 1),
            confirm_click(view, message_id=view.message.id + 1),
            confirm_click(view, channel_id=2002),
        ]
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            for interaction in rejected:
                await view.confirm.callback(interaction)
                self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])
            view._message_binding_ready = False
            await view.confirm.callback(confirm_click(view))
            executor.assert_not_awaited()
            view._message_binding_ready = True
            await view.confirm.callback(confirm_click(view))
            self.assertEqual(executor.await_count, 1)

    async def test_cancel_and_expiry_make_later_confirms_inert(self):
        for mode in ("cancel", "expiry"):
            with self.subTest(mode=mode):
                await reset_database()
                seed_member()
                product_id = seed_product()
                seed_design(product_id, message_id=109)
                view, _ = await self.offer(click(109), product_id)
                if mode == "cancel":
                    await view.cancel.callback(confirm_click(view))
                else:
                    await view.on_timeout()
                before = mutation_snapshot()
                with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
                    await view.confirm.callback(confirm_click(view))
                    executor.assert_not_awaited()
                self.assertEqual(mutation_snapshot(), before)

    async def test_unauthorized_concurrent_callbacks_do_not_consume_confirmation(self):
        product_id = seed_product()
        seed_design(product_id, message_id=110)
        view, _ = await self.offer(click(110), product_id)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await asyncio.gather(
                view.confirm.callback(confirm_click(view, user=USER + 1)),
                view.confirm.callback(confirm_click(view, user=USER + 2)))
            executor.assert_not_awaited()
            await view.confirm.callback(confirm_click(view))
            self.assertEqual(executor.await_count, 1)

    async def test_saved_design_changes_apply_to_already_published_messages(self):
        product_id = seed_product()
        design_id = seed_design(product_id, flag=False, message_id=111)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(click(111), product_id)
            executor.assert_awaited_once()

        update_design_flag(design_id, True)
        flagged = click(111)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(flagged, product_id)
            executor.assert_not_awaited()
            self.assertIsInstance(
                flagged.response.send_message.await_args.kwargs["view"], PurchaseConfirmView)

        update_design_flag(design_id, False)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(click(111), product_id)
            executor.assert_awaited_once()

    async def test_removed_publication_or_design_entry_invalidates_pending_confirmation(self):
        for mode in ("publication", "design"):
            with self.subTest(mode=mode):
                await reset_database()
                seed_member()
                product_id = seed_product()
                design_id = seed_design(product_id, message_id=112)
                view, _ = await self.offer(click(112), product_id)
                if mode == "publication":
                    execute("DELETE FROM shop_publications WHERE design_id=?", (design_id,))
                else:
                    update_design_flag(design_id, None)
                    raw = support.rows(
                        "SELECT design_json FROM shop_designs WHERE id=?", (design_id,))[0][0]
                    design = json.loads(raw)
                    design["action"]["entries"] = []
                    execute("UPDATE shop_designs SET design_json=? WHERE id=?",
                            (json.dumps(design), design_id))
                before = mutation_snapshot()
                confirmed = confirm_click(view)
                with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
                    await view.confirm.callback(confirmed)
                    executor.assert_not_awaited()
                self.assertEqual(mutation_snapshot(), before)

    async def test_insufficient_balance_after_confirmation_has_no_partial_reward(self):
        product_id = seed_product(price=250)
        seed_design(product_id, message_id=113)
        view, _ = await self.offer(click(113), product_id)
        execute("UPDATE economy SET balance=0")
        before = mutation_snapshot()
        confirmed = confirm_click(view)
        await view.confirm.callback(confirmed)
        self.assertEqual(mutation_snapshot(), before)
        self.assertEqual(support.rows("SELECT COUNT(*) FROM inventory_items"), [(0,)])
        self.assertEqual(support.rows("SELECT COUNT(*) FROM purchase_history"), [(0,)])

    async def test_real_free_purchase_mutates_only_after_confirmation(self):
        product_id = seed_product("Free Sticker", price=0)
        seed_design(product_id, message_id=114)
        before = mutation_snapshot()
        view, _ = await self.offer(click(114), product_id)
        self.assertEqual(mutation_snapshot(), before,
                         "opening the confirmation must not charge, deliver, or consume stock")
        await view.confirm.callback(confirm_click(view))
        self.assertEqual(
            [(row[0],) for row in support.rows("SELECT item_name FROM inventory_items")],
            [("Free Sticker",)])
        self.assertEqual(support.rows("SELECT balance FROM economy"), [(9000,)])
        self.assertEqual(
            support.rows("SELECT current_stock FROM shop_items WHERE id=?", (product_id,)),
            [(9,)])

    async def test_same_product_uses_clicked_design_and_legacy_stays_immediate(self):
        product_id = seed_product()
        seed_design(product_id, flag=True, message_id=201)
        seed_design(product_id, flag=False, message_id=202)
        seed_design(product_id, flag=None, message_id=203)
        for message_id, confirms in ((201, True), (202, False), (203, False), (999, False)):
            with self.subTest(message_id=message_id):
                interaction = click(message_id)
                with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
                    await process_purchase(interaction, product_id)
                    if confirms:
                        executor.assert_not_awaited()
                        self.assertIsInstance(
                            interaction.response.send_message.await_args.kwargs["view"],
                            PurchaseConfirmView)
                    else:
                        executor.assert_awaited_once_with(interaction, product_id)

    async def test_confirmation_still_applies_while_publication_is_updating(self):
        product_id = seed_product()
        seed_design(product_id, message_id=302, status="updating")
        interaction = click(302)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(interaction, product_id)
            executor.assert_not_awaited()
        self.assertIsInstance(
            interaction.response.send_message.await_args.kwargs["view"], PurchaseConfirmView)

    async def test_confirmation_lookup_is_guild_scoped(self):
        other_guild = GUILD + 1
        product_id = seed_product(guild=other_guild)
        seed_design(product_id, message_id=301, guild=other_guild)
        interaction = click(301, guild=GUILD)
        with patch("cogs.shop._process_purchase", new_callable=AsyncMock) as executor:
            await process_purchase(interaction, product_id)
            executor.assert_awaited_once_with(interaction, product_id)
        interaction.response.send_message.assert_not_awaited()

    async def test_prestige_keeps_one_informed_confirmation_and_canonical_completion(self):
        product_id = seed_product("Prestige III", kind="prestige", price=2500, tier=3)
        seed_design(product_id, message_id=401)
        view, embed = await self.offer(click(401), product_id)
        self.assertIn("resets your", embed.description)
        self.assertIn("level, XP", embed.description)

        currency = {
            "coins": {"name": "Coins", "emoji": "<:coin:1>"},
            "diamonds": {"name": "Diamonds", "emoji": "<:diamond:2>"},
        }
        confirmed_click = confirm_click(view)
        with patch("cogs.shop.get_currency_config", new_callable=AsyncMock,
                   return_value=currency), patch(
                       "cogs.shop._complete_prestige_purchase", new_callable=AsyncMock) as complete:
            await view.confirm.callback(confirmed_click)
            complete.assert_awaited_once_with(
                confirmed_click, guild_id=GUILD, user_id=USER, item_id=product_id,
                item_name="Prestige III", tier=3, price=2500)
        confirmed_click.response.send_message.assert_not_awaited()

        legacy_click = click()
        with patch("cogs.shop.get_currency_config", new_callable=AsyncMock,
                   return_value=currency), patch(
                       "cogs.shop._complete_prestige_purchase", new_callable=AsyncMock) as complete:
            await _process_purchase(legacy_click, product_id)
            complete.assert_not_awaited()
        self.assertIsInstance(
            legacy_click.response.send_message.await_args.kwargs["view"], PrestigeConfirmView)

    async def test_post_defer_delivery_failures_use_followup_not_initial_response(self):
        for uncertain in (True, False):
            with self.subTest(uncertain=uncertain):
                interaction = click()
                await interaction.response.defer(ephemeral=True)
                with patch("cogs.shop.claim_purchase_transition", new_callable=AsyncMock,
                           return_value=True), patch(
                               "cogs.shop.refund_purchase", new_callable=AsyncMock,
                               return_value={"refunded": True, "stock_returned": True,
                                             "complete": True}), patch(
                               "utils.timed_ownership.get_purchase", new_callable=AsyncMock,
                               return_value={"status": "refunded", "refunded": 1,
                                             "stock_returned": 1, "charged": 1,
                                             "stock_reserved": 1}):
                    await _compensate_failed_purchase(
                        interaction, op_id="op-test", delivery={
                            "success": False, "uncertain": uncertain,
                            "error": "Delivery failed.",
                        }, name="Confirmed item", pay_amount=250,
                        pay_currency="balance", free=False)
                interaction.followup.send.assert_awaited_once()
                interaction.response.send_message.assert_not_awaited()

    async def test_prestige_deferred_response_edits_original_interaction_response(self):
        interaction = click()
        await interaction.response.defer(ephemeral=True)
        await _edit_prestige_response(interaction, content="Done", embed=None, view=None)
        interaction.edit_original_response.assert_awaited_once_with(
            content="Done", embed=None, view=None)
        interaction.response.edit_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
