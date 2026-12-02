"""Run directly: .venv/bin/python tests/test_prestige_trade_integrity.py.
Uses the existing isolated temporary DB fixture; no Discord/network calls.
"""
import asyncio
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_prestige_blocker_fixes import (
    BlockerFixTests, DB, aiosqlite, prestige, shop,
)
import cogs.trade as trade_ui
import utils.trade_engine as trades
trades.DB_PATH = DB


class IntegrityTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = BlockerFixTests.asyncSetUp
    asyncTearDown = BlockerFixTests.asyncTearDown
    _guild_member = BlockerFixTests._guild_member
    _shop_item = BlockerFixTests._shop_item

    async def sql(self, query, args=()):
        async with aiosqlite.connect(DB) as db:
            rows = await (await db.execute(query, args)).fetchall()
            await db.commit()
            return rows

    async def seed_vi(self, stamp):
        await self.sql("INSERT INTO prestige_vi_activations VALUES (?,?,?)", (self.gid, self.uid, stamp))
        await self.sql("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,quantity,metadata) VALUES (?,?,?,'prestige',1,?)",
                       (self.gid, self.uid, 'Prestige VI', json.dumps({'prestige_tier': 6, 'equipped': True})))

    async def test_confirmation_commit_and_precommit_failure(self):
        guild, member, bot = await self._guild_member()
        item = await self._shop_item(1, 0)
        interaction = SimpleNamespace(user=member, response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(side_effect=AssertionError('second response'))),
                                      edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))
        for success in (True, False):
            view = shop.PrestigeConfirmView(self.uid, self.gid, item, 'Prestige I', 1, 0)
            await view.confirm.callback(interaction)
            self.assertEqual(interaction.edit_original_response.await_count, 1 if success else 2)
            interaction.followup.send.assert_not_awaited()
            payload = interaction.edit_original_response.call_args.kwargs
            self.assertIsNone(payload['view'])
            self.assertEqual(payload['embed'] is not None, success)
        self.assertEqual(await self.sql('SELECT prestige FROM levels WHERE guild_id=? AND user_id=?', (self.gid, self.uid)), [(1,)])
        self.assertEqual(await self.sql('SELECT balance FROM economy WHERE guild_id=? AND user_id=?', (self.gid, self.uid)), [(0,)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM purchase_history'), [(1,)])

    async def test_trade_all_tiers_equipped_and_unequipped(self):
        await trades.ensure_trade_table()
        await self.sql("INSERT INTO economy (guild_id,user_id,balance,diamonds) VALUES (?,?,1000,10)", (self.gid, 33))
        for tier in range(1, 7):
            for equipped in (True, False):
                await self.sql('DELETE FROM inventory_items')
                name = 'Prestige ' + prestige.tier_label(tier)
                await self.sql("INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,quantity,metadata) VALUES (?,?,?,'prestige',1,?)",
                               (self.gid, self.uid, name, json.dumps({'prestige_tier': tier, 'equipped': equipped})))
                before = await self.sql('SELECT * FROM inventory_items')
                result = await trades.execute_trade(self.gid, self.uid, {'coins': 10, 'diamonds': 0, 'items': {name: 1}}, 33, {'coins': 1, 'diamonds': 0, 'items': {}})
                self.assertFalse(result['success'], result)
                self.assertIn('Prestige', result['error'])
                self.assertEqual(await self.sql('SELECT * FROM inventory_items'), before)
                # Forging the same item on the second leg must also fail.
                result = await trades.execute_trade(self.gid, 33, {'coins': 1, 'diamonds': 0, 'items': {}}, self.uid,
                                                    {'coins': 10, 'diamonds': 0, 'items': {name: 1}})
                self.assertFalse(result['success'], result)
                self.assertEqual(await self.sql('SELECT * FROM inventory_items'), before)
                self.assertEqual(await self.sql('SELECT balance FROM economy WHERE guild_id=? AND user_id=?', (self.gid, self.uid)), [(1000,)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM trade_history'), [(0,)])

    async def test_picker_excludes_prestige(self):
        session = trade_ui.TradeSession(self.gid, SimpleNamespace(id=self.uid), SimpleNamespace(id=33))
        from utils.currency import get_currency_config
        view = trade_ui.TradeView(session, await get_currency_config(self.gid))
        interaction = SimpleNamespace(user=SimpleNamespace(id=self.uid), response=SimpleNamespace(send_message=AsyncMock(), send_modal=AsyncMock()))
        items = [{'item_name': 'Prestige ' + prestige.tier_label(t), 'item_type': 'prestige', 'quantity': 1} for t in range(1, 7)]
        items.append({'item_name': 'Apple', 'item_type': 'item', 'quantity': 1})
        with patch.object(trade_ui, 'get_inventory', AsyncMock(return_value=items)):
            await view.offer_item.callback(interaction)
        picker = interaction.response.send_message.call_args.kwargs['view']
        self.assertEqual([o.value for o in picker.children[0].options], ['Apple'])

    async def test_stale_departure_preserves_new_vi(self):
        await self.seed_vi('2026-12-02 12:00:00')
        before = await self.sql('SELECT * FROM inventory_items')
        await prestige.expire_vi_activation(self.gid, self.uid, before=datetime(2026, 12, 2, 11, tzinfo=timezone.utc))
        self.assertEqual(await self.sql('SELECT * FROM inventory_items'), before)
        self.assertEqual(len(await self.sql('SELECT * FROM prestige_vi_activations')), 1)

    async def test_departure_removes_old_and_orphan_vi(self):
        await self.seed_vi('2026-12-02 10:00:00')
        for orphan in (False, True):
            if orphan:
                await self.seed_vi('2026-12-02 10:00:00')
                await self.sql('DELETE FROM prestige_vi_activations')
            await prestige.expire_vi_activation(self.gid, self.uid, before=datetime(2026, 12, 2, 11, tzinfo=timezone.utc))
            self.assertEqual(await self.sql('SELECT * FROM inventory_items'), [])
            self.assertEqual(await self.sql('SELECT * FROM prestige_vi_activations'), [])

    async def test_legacy_vi_role_only_full_unboost(self):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(101), guild.get_role(106)]
        await self.sql('UPDATE levels SET prestige=6 WHERE guild_id=? AND user_id=?', (self.gid, self.uid))
        result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertTrue(result['removed'], result)
        self.assertEqual(member.remove_calls, [106])
        self.assertIn(guild.get_role(101), member.roles)
        self.assertEqual(await self.sql('SELECT prestige FROM levels'), [(6,)])

    async def test_failed_acknowledgement_never_purchases(self):
        item = await self._shop_item(1, 0)
        view = shop.PrestigeConfirmView(self.uid, self.gid, item, 'Prestige I', 1, 0)
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock(side_effect=RuntimeError('offline'))))
        with self.assertRaises(RuntimeError):
            await view.confirm.callback(interaction)
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM purchase_history'), [(0,)])
        self.assertEqual(await self.sql('SELECT balance FROM economy'), [(1000,)])

    async def test_departure_waiting_on_replacement_preserves_new_state(self):
        await self.seed_vi('2026-12-02 10:00:00')
        async with aiosqlite.connect(DB) as writer:
            await writer.execute('BEGIN IMMEDIATE')
            await writer.execute("UPDATE prestige_vi_activations SET activated_at='2026-12-02 12:00:00'")
            started = asyncio.Event()
            async def expire():
                started.set()
                await prestige.expire_vi_activation(self.gid, self.uid, before=datetime(2026, 12, 2, 11, tzinfo=timezone.utc))
            task = asyncio.create_task(expire())
            await started.wait()
            # Writer owns the transaction while expiry starts; replacement commits
            # before expiry can acquire its write reservation.
            await writer.commit()
            await task
        self.assertEqual(await self.sql('SELECT activated_at FROM prestige_vi_activations'), [('2026-12-02 12:00:00',)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM inventory_items'), [(1,)])

    async def test_legacy_vi_guards(self):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        member.premium_since = datetime.now(timezone.utc)
        result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertFalse(result['removed'])
        member.premium_since = None
        with patch.object(guild, 'fetch_member', AsyncMock(side_effect=RuntimeError('unavailable'))):
            result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertTrue(result['preserved'])
        with patch('utils.timed_ownership.role_removal_blocked', AsyncMock(return_value='other entitlement')):
            await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertEqual(member.remove_calls, [])
        await self.sql('UPDATE prestige_roles SET role_id=106 WHERE tier=1')
        result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertTrue(result['preserved'])
        self.assertEqual(member.remove_calls, [])


if __name__ == '__main__':
    unittest.main(defaultTest='IntegrityTests', verbosity=2)
