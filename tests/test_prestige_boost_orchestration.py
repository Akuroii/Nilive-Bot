"""Phase D: real Boost orchestration, isolated SQLite and local Discord doubles.
Run: .venv/bin/python tests/test_prestige_boost_orchestration.py
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import test_prestige_trade_integrity as fixtures
from test_prestige_blocker_fixes import FakeMember
import cogs.boost as boost

prestige = fixtures.prestige
boost.DB_PATH = fixtures.DB


class BoostOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.IntegrityTests.asyncSetUp
    asyncTearDown = fixtures.IntegrityTests.asyncTearDown
    _guild_member = fixtures.IntegrityTests._guild_member
    sql = fixtures.IntegrityTests.sql
    seed_vi = fixtures.IntegrityTests.seed_vi

    async def context(self, *, boosting=True, cached_boosting=False):
        now = datetime.now(timezone.utc)
        guild, cached, bot = await self._guild_member(
            premium_since=now - timedelta(days=1) if cached_boosting else None)
        cached.roles = [guild.get_role(106)]
        live = FakeMember(self.uid, guild, roles=list(cached.roles),
                          premium_since=now - timedelta(days=1) if boosting else None)
        # REST fetch does not update discord.py's guild member cache.
        guild.fetch_member = AsyncMock(return_value=live)
        guild.get_role(106).members = [cached]
        bot.guilds = []  # Only the real Prestige startup scan, no history scan.
        await self.seed_vi((now - timedelta(hours=1)).isoformat())
        return guild, cached, live, boost.Boost(bot)

    async def state(self):
        return (await self.sql('SELECT * FROM prestige_vi_activations'),
                await self.sql('SELECT * FROM inventory_items'))

    async def assert_preserved(self, before, guild, cached, live):
        self.assertEqual(await self.state(), before)
        self.assertEqual(cached.remove_calls, [])
        self.assertEqual(live.remove_calls, [])
        self.assertIn(guild.get_role(106), live.roles)
        # No implementation should patch Discord's internal cache to pass this.
        self.assertIs(guild.get_member(self.uid), cached)

    async def test_reconcile_preserves_live_booster_despite_nonbooster_cache(self):
        guild, cached, live, cog = await self.context()
        before = await self.state()
        with patch.object(prestige, 'get_effective_prestige', wraps=prestige.get_effective_prestige) as effective:
            await cog._reconcile_prestige(cached)
        await self.assert_preserved(before, guild, cached, live)
        guild.fetch_member.assert_awaited()
        effective.assert_not_awaited()  # No stale-cache deletion after live verification.
        self.assertIsNone(cached.premium_since)

    async def test_reconcile_cleans_genuine_full_unboost(self):
        guild, cached, live, cog = await self.context(boosting=False)
        await cog._reconcile_prestige(cached)
        self.assertEqual(await self.state(), ([], []))
        self.assertEqual(live.remove_calls, [106])

    async def test_reconcile_failed_fetch_preserves_state(self):
        guild, cached, live, cog = await self.context()
        before = await self.state()
        guild.fetch_member.side_effect = RuntimeError('offline fixture')
        await cog._reconcile_prestige(cached)
        await self.assert_preserved(before, guild, cached, live)

    async def test_reconcile_partial_boost_preserves_state(self):
        guild, cached, live, cog = await self.context(cached_boosting=True)
        before = await self.state()
        await cog._reconcile_prestige(cached)
        await self.assert_preserved(before, guild, cached, live)

    async def test_on_ready_preserves_live_booster_with_stale_cache(self):
        guild, cached, live, cog = await self.context()
        before = await self.state()
        await cog.on_ready()
        await self.assert_preserved(before, guild, cached, live)

    async def test_on_ready_cleans_genuine_full_unboost(self):
        guild, cached, live, cog = await self.context(boosting=False)
        await cog.on_ready()
        self.assertEqual(await self.state(), ([], []))
        self.assertEqual(live.remove_calls, [106])

    async def member_update(self, *, boosting):
        guild, cached, live, cog = await self.context(boosting=boosting)
        before_state = await self.state()
        before_member = FakeMember(self.uid, guild, roles=list(cached.roles),
                                   premium_since=datetime.now(timezone.utc) - timedelta(days=1))
        # Isolate the unrelated boost-ledger bookkeeping, not Prestige orchestration.
        with patch.object(boost, 'clear_member_boost_session', AsyncMock()):
            await cog.on_member_update(before_member, cached)
        if boosting:
            await self.assert_preserved(before_state, guild, cached, live)
        else:
            self.assertEqual(await self.state(), ([], []))
            self.assertEqual(live.remove_calls, [106])

    async def test_on_member_update_preserves_live_reboost(self):
        await self.member_update(boosting=True)

    async def test_on_member_update_cleans_genuine_full_unboost(self):
        await self.member_update(boosting=False)


if __name__ == '__main__':
    unittest.main(defaultTest='BoostOrchestrationTests', verbosity=2)
