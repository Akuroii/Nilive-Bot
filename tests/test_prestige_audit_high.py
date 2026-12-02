"""H1/H2/H3 regressions. Run: .venv/bin/python tests/test_prestige_audit_high.py.
All databases are temporary; Discord interactions are local doubles.
"""
import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_prestige_trade_integrity as fixtures

prestige, shop = fixtures.prestige, fixtures.shop


class HighAuditTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.IntegrityTests.asyncSetUp
    asyncTearDown = fixtures.IntegrityTests.asyncTearDown
    _guild_member = fixtures.IntegrityTests._guild_member
    _shop_item = fixtures.IntegrityTests._shop_item
    sql = fixtures.IntegrityTests.sql
    seed_vi = fixtures.IntegrityTests.seed_vi

    async def state(self):
        return (await self.sql('SELECT * FROM prestige_vi_activations'),
                await self.sql('SELECT * FROM inventory_items'))

    async def test_unboost_revalidates_after_waiting_for_slot_lock(self):
        from utils.equip_engine import slot_lock
        from test_prestige_blocker_fixes import FakeMember
        guild, old, bot = await self._guild_member()
        old.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        lock = slot_lock(self.gid, self.uid)
        waiting = asyncio.Event()
        class ObservedLock:
            async def __aenter__(self):
                waiting.set()
                await lock.acquire()
            async def __aexit__(self, *args):
                lock.release()
        await lock.acquire()
        try:
            with patch('utils.equip_engine.slot_lock', return_value=ObservedLock()):
                task = asyncio.create_task(prestige.handle_vi_full_unboost(bot, guild, old))
                await asyncio.wait_for(waiting.wait(), 2)
                # A reboost/activation finishes before the queued cleanup gets the lock.
                current = FakeMember(self.uid, guild, roles=list(old.roles), premium_since=datetime.now(timezone.utc))
                guild.members[self.uid] = current
                await self.sql('UPDATE prestige_vi_activations SET activated_at=?', (datetime.now(timezone.utc).isoformat(),))
                before = await self.state()
                lock.release()
                result = await asyncio.wait_for(task, 2)
            self.assertEqual(await self.state(), before)
            self.assertFalse(result['removed'], result)
            self.assertEqual(current.remove_calls, [])
            self.assertIn(guild.get_role(106), current.roles)
        finally:
            if lock.locked():
                lock.release()

    async def test_unboost_preserves_replacement_during_external_checks(self):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        replacement = []
        async def replace(*args, **kw):
            await self.sql('DELETE FROM prestige_vi_activations')
            await self.sql('DELETE FROM inventory_items')
            await self.seed_vi(datetime.now(timezone.utc).isoformat())
            replacement.append(await self.state())
            return None
        with patch('utils.timed_ownership.role_removal_blocked', side_effect=replace):
            result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertEqual(await self.state(), replacement[0])
        self.assertFalse(result['removed'], result)
        self.assertEqual(member.remove_calls, [])

    async def test_activation_waits_for_slot_lock(self):
        from utils.equip_engine import slot_lock
        guild, member, bot = await self._guild_member(premium_since=datetime.now(timezone.utc) - timedelta(days=1))
        item = await self._shop_item(6, 0)
        lock = slot_lock(self.gid, self.uid)
        resolving = asyncio.Event()
        original = prestige._resolve_member
        async def resolve(*args, **kw):
            resolving.set()
            return await original(*args, **kw)
        async with lock:
            with patch.object(prestige, '_resolve_member', side_effect=resolve):
                task = asyncio.create_task(prestige.activate_booster_prestige(self.gid, self.uid, 0, item_id=item, bot=bot))
                # A deterministic event-loop checkpoint, not a timing sleep.
                checkpoint = asyncio.Event()
                asyncio.get_running_loop().call_soon(checkpoint.set)
                await checkpoint.wait()
                attempted_before_lock = resolving.is_set()
        await asyncio.wait_for(task, 2)
        self.assertFalse(attempted_before_lock, 'activation resolved member before acquiring slot lock')

    async def test_sync_uses_live_cleanup_without_nested_slot_lock(self):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        # A stale caller's effective=6 cannot prevent authoritative full-unboost cleanup.
        result = await asyncio.wait_for(prestige.sync_prestige_roles(bot, guild, member, effective_tier=6), 2)
        self.assertTrue(result['success'], result)
        self.assertEqual(await self.state(), ([], []))
        self.assertEqual(member.remove_calls, [106])

    async def test_discord_awaits_do_not_hold_sqlite_writer(self):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        original_fetch, original_remove = guild.fetch_member, member.remove_roles
        async def probe_writer():
            async with fixtures.aiosqlite.connect(fixtures.DB, timeout=0.05) as db:
                await db.execute('BEGIN IMMEDIATE')
                await db.rollback()
        async def fetch(uid):
            await probe_writer()
            return await original_fetch(uid)
        async def remove(*args, **kw):
            await probe_writer()
            await original_remove(*args, **kw)
        async def entitled(*args, **kw):
            await probe_writer()
            return None
        with patch.object(guild, 'fetch_member', side_effect=fetch), patch.object(member, 'remove_roles', side_effect=remove), patch('utils.timed_ownership.role_removal_blocked', side_effect=entitled):
            result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertTrue(result['removed'], result)

    async def test_reboost_during_final_entitlement_check_preserves_role(self):
        from test_prestige_blocker_fixes import FakeMember
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        calls = 0
        async def entitled(*args, **kw):
            nonlocal calls
            calls += 1
            if calls == 2:
                guild.members[self.uid] = FakeMember(self.uid, guild, roles=list(member.roles), premium_since=datetime.now(timezone.utc))
            return None
        with patch('utils.timed_ownership.role_removal_blocked', side_effect=entitled):
            result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertFalse(result['removed'], result)
        self.assertTrue(result['partial'], result)
        self.assertEqual(member.remove_calls, [])
        self.assertIn(guild.get_role(106), guild.members[self.uid].roles)

    async def test_real_entitlement_reader_cannot_mutate_vi_before_guarded_cleanup(self):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        self.removal_patcher.stop()
        with patch.object(prestige, 'get_effective_prestige', AsyncMock(side_effect=AssertionError('destructive Prestige entitlement read'))) as effective:
            result = await prestige.handle_vi_full_unboost(bot, guild, member)
            effective.assert_not_awaited()
        self.assertTrue(result['removed'], result)
        self.assertEqual(await self.state(), ([], []))

    async def receipt_case(self, failure):
        guild, member, bot = await self._guild_member()
        item = await self._shop_item(1, 0)
        interaction = SimpleNamespace(user=member, response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))
        secret = RuntimeError('internal-secret-error')
        if failure == 'edit_once':
            interaction.edit_original_response.side_effect = [secret, None]
        elif failure in ('edit_all', 'delivery_all'):
            interaction.edit_original_response.side_effect = secret
        if failure == 'delivery_all':
            interaction.followup.send.side_effect = secret
        view = shop.PrestigeConfirmView(self.uid, self.gid, item, 'Prestige I', 1, 0)
        from contextlib import ExitStack
        with ExitStack() as stack:
            purchase = stack.enter_context(patch.object(prestige, 'purchase_prestige', wraps=prestige.purchase_prestige))
            if failure == 'currency':
                stack.enter_context(patch.object(shop, 'get_currency_config', AsyncMock(side_effect=secret)))
            if failure == 'embed':
                stack.enter_context(patch.object(shop.discord, 'Embed', side_effect=secret))
            await view.confirm.callback(interaction)
            self.assertEqual(purchase.await_count, 1)
        self.assertEqual(await self.sql('SELECT balance,diamonds FROM economy'), [(0, 10)])
        self.assertEqual(await self.sql('SELECT prestige,xp,level FROM levels'), [(1, 500, 3)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM purchase_history'), [(1,)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM inventory_items'), [(1,)])
        recovery = 'Purchase completed. Check /inventory.'
        attempts = interaction.edit_original_response.call_args_list + interaction.followup.send.call_args_list
        messages = [c.kwargs.get('content', c.args[0] if c.args else None) for c in attempts]
        self.assertIn(recovery, messages)
        self.assertNotIn('internal-secret-error', str(messages))
        if failure in ('edit_all', 'delivery_all'):
            interaction.followup.send.assert_awaited_once_with(recovery, ephemeral=True)
        else:
            interaction.followup.send.assert_not_awaited()
            self.assertEqual(interaction.edit_original_response.call_args.kwargs, {'content': recovery, 'embed': None, 'view': None})

    async def test_postcommit_currency_failure(self):
        await self.receipt_case('currency')

    async def test_postcommit_embed_failure(self):
        await self.receipt_case('embed')

    async def test_postcommit_edit_failure(self):
        await self.receipt_case('edit_once')

    async def test_postcommit_edit_unavailable_uses_success_followup(self):
        await self.receipt_case('edit_all')

    async def test_postcommit_all_delivery_unavailable_never_retries_purchase(self):
        await self.receipt_case('delivery_all')

    async def test_precommit_database_failure_rolls_back_without_success(self):
        guild, member, bot = await self._guild_member()
        item = await self._shop_item(1, 0)
        await self.sql("CREATE TRIGGER reject_inventory BEFORE INSERT ON inventory_items BEGIN SELECT RAISE(ABORT,'internal-secret-error'); END")
        interaction = SimpleNamespace(user=member, response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()))
        try:
            await shop.PrestigeConfirmView(self.uid, self.gid, item, 'Prestige I', 1, 0).confirm.callback(interaction)
        finally:
            await self.sql('DROP TRIGGER reject_inventory')
        self.assertEqual(await self.sql('SELECT balance FROM economy'), [(1000,)])
        self.assertEqual(await self.sql('SELECT prestige FROM levels'), [(0,)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM purchase_history'), [(0,)])
        self.assertEqual(await self.sql('SELECT COUNT(*) FROM inventory_items'), [(0,)])
        self.assertNotIn('internal-secret-error', str(interaction.followup.send.call_args_list))
        self.assertNotIn('Purchase completed', str(interaction.edit_original_response.call_args_list))

    async def removal_failure(self, hierarchy):
        guild, member, bot = await self._guild_member()
        member.roles = [guild.get_role(106)]
        await self.seed_vi((datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
        member._remove_err = None if hierarchy else RuntimeError('discord unavailable')
        with patch('utils.permissions.check_bot_role_position', return_value=(not hierarchy, 'hierarchy blocked')):
            result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertFalse(result['removed'], result)
        self.assertTrue(result['partial'], result)
        self.assertTrue(result['state_removed'], result)
        self.assertEqual(result['stale_roles'], [106])
        self.assertEqual(await self.state(), ([], []))
        self.assertIn(guild.get_role(106), member.roles)
        # Existing role-holder discovery can retry after DB state has gone.
        member._remove_err = None
        result = await prestige.handle_vi_full_unboost(bot, guild, member)
        self.assertTrue(result['removed'], result)
        self.assertNotIn(guild.get_role(106), member.roles)

    async def test_hierarchy_failure_is_partial_and_retryable(self):
        await self.removal_failure(True)

    async def test_api_failure_is_partial_and_retryable(self):
        await self.removal_failure(False)


if __name__ == '__main__':
    unittest.main(defaultTest='HighAuditTests', verbosity=2)
