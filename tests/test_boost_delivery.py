"""Run: python tests/test_boost_delivery.py. SQLite + simulated Discord only."""
import asyncio
import io
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from phase1_support import GUILD, USER, execute, reset_database, rows
from cogs.boost import Boost
from utils import boost_roles, boost_ledger
from utils.equip_engine import slot_lock

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
B1, B2 = 8112, 8113


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        boost_roles._warnings.clear()
        execute('INSERT INTO boost_config(guild_id,boost1_role_id,boost2_role_id) VALUES(?,?,?)',
                (GUILD, B1, B2))
        self.roles = {rid: NS(id=rid, position=1, name=str(rid), mention=str(rid), managed=False)
                      for rid in (B1, B2)}
        self.client()
        self.person = self.member()

    def client(self):
        self.cache = {}
        self.guild = NS(id=GUILD, members=self.cache.values(), get_member=self.cache.get,
                        get_role=self.roles.get, premium_subscription_count=100,
                        fetch_member=AsyncMock(side_effect=self.cache.get),
                        me=NS(top_role=NS(position=20), guild_permissions=NS(manage_roles=True)))
        self.bot = NS(get_guild=lambda gid: self.guild, guilds=[self.guild])
        self.cog = Boost(self.bot)
        self.cog._reconcile_prestige = AsyncMock()

    def member(self, uid=USER, at=START, held=()):
        m = self.cache[uid] = NS(id=uid, guild=self.guild, premium_since=at, roles=list(held))
        m.add_roles = AsyncMock(side_effect=lambda role, reason: m.roles.append(role))
        m.remove_roles = AsyncMock(side_effect=lambda role, reason: m.roles.remove(role))
        return m

    def message(self, member, n=1, seconds=1):
        at = member.premium_since + timedelta(seconds=seconds)
        return NS(guild=self.guild, author=member, type=discord.MessageType.premium_guild_subscription,
                  id=discord.utils.time_snowflake(at), content=str(n), created_at=at)

    async def start(self, m):
        await self.cog.on_member_update(NS(premium_since=None, roles=[]), m)

    async def scan(self):
        return await self.cog.reconcile_guild_boost_ledger(self.guild)

    def state(self, rid=B1, uid=USER, start=START):
        found = rows('SELECT status FROM member_boost_role_state WHERE guild_id=? AND user_id=? '
                     'AND role_id=? AND session_premium_since=?', (GUILD, uid, rid, start.isoformat()))
        return found[0][0] if found else None

    async def test_admin_removal_of_delivered_role_restores_a_still_eligible_member(self):
        # A confirmed-delivered reward stripped by someone other than Nero,
        # while the member remains eligible, must be restored -- not left
        # suppressed indefinitely (production bug: Infinity Aura not
        # restored after an admin manually removed it).
        m = self.person
        msg = self.message(m, 2)
        await self.cog.on_message(msg)
        self.assertEqual((self.state(), self.state(B2)), ('delivered', 'delivered'))
        before = NS(premium_since=START, roles=list(m.roles))
        baseline_awaits = m.add_roles.await_count
        m.roles.clear()
        await self.cog.on_member_update(before, m)
        self.assertEqual((self.state(), self.state(B2)), ('delivered', 'delivered'))
        self.assertEqual(sorted(r.id for r in m.roles), sorted((B1, B2)))
        self.assertEqual(m.add_roles.await_count - baseline_awaits, 2)
        self.assertEqual(await boost_ledger.get_session_boost_count(GUILD, USER, START), (2, True))

    async def test_admin_removal_of_a_role_the_member_was_never_granted_is_not_regranted(self):
        # Contrast case: a member who only ever qualified for tier 1 loses a
        # tier-2 role they should never have held -- that must stay removed.
        # Policy change: removal no longer writes a terminal "suppressed" row.
        # The tier-2 entitlement stays UNKNOWN (no boost-count evidence), so it
        # is never re-derived or re-granted, but it is also not permanently
        # poisoned: later verified evidence can still grant it.
        m = self.person
        await self.start(m)  # tier 1 only, no boost-count evidence
        self.assertEqual(self.state(), 'delivered')
        before = NS(premium_since=START, roles=list(m.roles))
        # Simulate B2 having been present (e.g. manually granted) then pulled.
        m.roles.append(self.roles[B2])
        before2 = NS(premium_since=START, roles=list(m.roles))
        m.roles.remove(self.roles[B2])
        await self.cog.on_member_update(before2, m)
        self.assertIsNone(self.state(B2))
        self.assertNotIn(self.roles[B2], m.roles)

    async def test_offline_removal_of_a_documented_delivery_is_restored(self):
        await self.start(self.person)
        self.assertEqual(self.state(), 'delivered')
        self.client()  # Discord admin removed it while Nero was stopped
        m = self.member()
        await self.scan()
        # Policy change: a documented delivery that vanished while the bot was
        # offline is restored, not retired. The old "suppressed" row treated the
        # absence as final and stranded eligible members without their reward.
        self.assertEqual(self.state(), 'delivered')
        m.add_roles.assert_awaited_once()
        self.client()
        later = START + timedelta(days=1)
        new = self.member(at=later)
        await self.scan()
        await self.scan()
        self.assertEqual(self.state(start=later), 'delivered')
        self.assertEqual(self.state(), 'delivered')
        self.assertEqual(new.roles, [self.roles[B1]])
        new.add_roles.assert_awaited_once()

    async def test_undocumented_absence_with_ledger_evidence_is_a_first_grant(self):
        await boost_ledger.record_boost_system_message(self.guild, self.message(self.person, 2))
        log = io.StringIO()
        with redirect_stdout(log):
            await self.scan()
            await self.scan()
        # Policy change: the boost is documented by the system message but no
        # delivery is recorded, so the absence is an unproven *first* grant
        # rather than an error. The eligible member receives the reward once;
        # roles are a set, so a re-grant can never duplicate anything.
        self.assertEqual((self.state(), self.state(B2)), ('delivered', 'delivered'))
        self.assertEqual(sorted(r.id for r in self.person.roles), sorted((B1, B2)))
        self.person.add_roles.assert_awaited()

    async def test_simultaneous_message_transition_and_scan_claim_once(self):
        m = self.person
        msg = self.message(m, 2)
        await asyncio.gather(self.cog.on_message(msg), self.cog.on_message(msg), self.start(m), self.scan())
        self.assertCountEqual(m.roles, self.roles.values())
        self.assertEqual(m.add_roles.await_count, 2)
        self.assertEqual(rows('SELECT boost_delta FROM member_boost_events'), [(2,)])
        self.assertEqual((self.state(), self.state(B2)), ('delivered', 'delivered'))

    async def test_committed_live_evidence_reserves_work_even_if_bot_stops_before_http(self):
        await boost_ledger.record_boost_system_message(self.guild, self.message(self.person, 2), live_event=True)
        self.assertEqual((self.state(), self.state(B2)), ('pending', 'pending'))
        self.client()
        m = self.member()
        # Two independent delivery workers bypass the process-local slot lock
        # here to exercise the SQLite claim, as on separate bot processes.
        await asyncio.gather(*(boost_roles.deliver_pending(self.guild, USER, B1, START.isoformat())
                               for _ in range(2)))
        self.assertEqual(m.add_roles.await_count, 1)
        await self.scan()
        self.assertEqual(m.add_roles.await_count, 2)
        self.assertCountEqual(m.roles, self.roles.values())

    async def test_deterministic_rejection_recovers_and_does_not_block_other_member(self):
        a, b = self.person, self.member(USER+1)
        for m in (a, b):
            await self.cog._sync_rewards(self.guild, m, START.isoformat(), new_session=True, deliver=False)
        async def forbidden(role, reason):
            self.assertEqual(self.state(), 'in_flight')
            execute('UPDATE boost_config SET enabled=1')  # no writer transaction during HTTP
            raise discord.Forbidden(NS(status=403, reason='Forbidden'), 'permission denied')
        a.add_roles.side_effect = forbidden
        await self.scan()
        self.assertEqual(self.state(), 'pending')
        self.assertEqual(self.state(uid=b.id), 'delivered')
        self.client()
        retried = self.member()
        await self.scan()
        retried.add_roles.assert_awaited_once()
        self.assertEqual(self.state(), 'delivered')

    async def test_timeout_is_verified_then_retried_not_blindly_regranted(self):
        # POLICY: a timeout is ambiguous. The preflight verifies the member with
        # Discord; when the role is verifiably ABSENT the grant did not take
        # effect, so the obligation stays 'pending' and is retried once instead
        # of being parked in 'in_flight' forever. It is still never re-sent
        # without that verification (see the restart/claim tests).
        m = self.person
        m.add_roles.side_effect = TimeoutError('unknown result')
        await self.start(m)
        self.assertEqual(self.state(), 'pending')
        self.assertEqual(self.guild.fetch_member.await_count, 2)  # preflight + verify
        self.client()
        fresh = self.member()
        await self.scan()
        self.assertEqual(self.state(), 'delivered')
        fresh.add_roles.assert_awaited_once()

    async def test_unboost_while_waiting_for_lock_and_during_http(self):
        m = self.person
        await self.cog._sync_rewards(self.guild, m, START.isoformat(), new_session=True, deliver=False)
        async with slot_lock(GUILD, USER):
            task = asyncio.create_task(self.cog._give_role(self.guild, m, B1))
            await asyncio.sleep(0)
            m.premium_since = None
        await task
        m.add_roles.assert_not_awaited()
        now = START + timedelta(days=1)
        m.premium_since = now
        async def unboost_during_add(role, reason):
            m.roles.append(role)
            m.premium_since = None
        async def remove(role, reason):
            self.assertEqual(self.state(start=now), 'removing')
            m.roles.remove(role)
        m.add_roles.side_effect, m.remove_roles.side_effect = unboost_during_add, remove
        await self.start(m)
        self.assertEqual(m.roles, [])
        self.assertEqual(self.state(start=now), 'retired')
        m.remove_roles.assert_awaited_once()

    async def test_reboost_replaces_cached_member_during_entitlement_check(self):
        await self.start(self.person)
        after = self.member(at=None, held=[self.roles[B1]])
        async def reboost(*args, **kwargs):
            self.member(at=START+timedelta(days=1), held=after.roles)
            return None
        with patch('utils.boost_roles.role_removal_blocked', side_effect=reboost):
            await self.cog.on_member_update(self.person, after)
        after.remove_roles.assert_not_awaited()
        self.cache[USER].remove_roles.assert_not_awaited()

    async def test_nero_tier_retirement_is_not_an_admin_removal_or_an_auto_retry(self):
        m = self.person
        m.premium_subscription_count = 2
        await self.start(m)
        before = NS(premium_since=START, premium_subscription_count=2, roles=list(m.roles))
        m.premium_subscription_count = 1
        await self.cog.on_member_update(before, m)
        self.assertEqual(self.state(B2), 'retired')
        echo = NS(premium_since=START, premium_subscription_count=1, roles=before.roles)
        await self.cog.on_member_update(echo, m)
        await self.scan()
        self.assertEqual(m.roles, [self.roles[B1]])
        self.assertEqual(self.state(B2), 'retired')
        m.premium_subscription_count = 2
        await self.cog.on_member_update(NS(premium_since=START, premium_subscription_count=1,
                                            roles=list(m.roles)), m)
        self.assertEqual(self.state(B2), 'delivered')
        self.assertCountEqual(m.roles, self.roles.values())

    async def test_managed_and_native_roles_never_mutated_and_warnings_deduplicated(self):
        native, integration = self.roles[B1], self.roles[B2]
        self.guild.premium_subscriber_role = native
        integration.managed = True
        native.is_assignable = integration.is_assignable = lambda: True
        m = self.person
        m.premium_subscription_count = 2
        log = io.StringIO()
        with redirect_stdout(log):
            await self.start(m)
            await self.scan()
            await self.scan()
            ended = self.member(at=None, held=[native, integration])
            await self.cog.on_member_update(m, ended)
        m.add_roles.assert_not_awaited()
        ended.remove_roles.assert_not_awaited()
        self.assertEqual(log.getvalue().count('managed by an integration'), 2)
        itx = NS(guild=self.guild, response=NS(send_message=AsyncMock()))
        await Boost.boost_setup.callback(self.cog, itx, boost1_role=integration)
        self.assertIn('managed', itx.response.send_message.await_args.args[0])
        self.assertEqual(rows('SELECT boost1_role_id, boost2_role_id FROM boost_config'), [(B1,B2)])

    async def test_rest_session_contradicts_cache_no_add_or_removal(self):
        m = self.person
        self.guild.fetch_member.side_effect = lambda uid: NS(id=uid, premium_since=None, roles=[])
        await self.start(m)
        m.add_roles.assert_not_awaited()
        self.assertEqual(self.state(), 'pending')
        ended = self.member(at=None, held=[self.roles[B1]])
        self.guild.fetch_member.side_effect = lambda uid: NS(id=uid, premium_since=START, roles=ended.roles)
        await self.cog.on_member_update(m, ended)
        ended.remove_roles.assert_not_awaited()

    async def test_fast_reboost_ignores_previous_session_message_inside_clock_skew(self):
        old = self.message(self.person, 2)
        await self.cog.on_message(old)
        ended = self.member(at=None, held=self.person.roles)
        await self.cog.on_member_update(self.person, ended)
        m = self.member(at=START+timedelta(seconds=40))
        await self.start(m)
        await self.cog.on_message(old)
        self.assertEqual(m.roles, [self.roles[B1]])
        self.assertEqual(rows('SELECT * FROM member_boost_events'), [])
        # A queued event for the previous session cannot erase new evidence.
        await self.cog.on_message(self.message(m))
        await self.cog.on_member_update(self.person, ended)
        self.assertEqual(rows('SELECT session_premium_since FROM member_boost_events'),
                         [(m.premium_since.isoformat(),)])

    async def test_stale_unboost_or_fetch_failure_cannot_erase_active_boost_evidence(self):
        active = self.person
        await self.cog.on_message(self.message(active, 2))
        ended = self.member(at=None, held=active.roles)
        for response in (lambda uid: active, TimeoutError('unavailable')):
            self.guild.fetch_member.side_effect = response
            await self.cog.on_member_update(active, ended)
            await self.scan()
            self.assertEqual(rows('SELECT boost_delta FROM member_boost_events'), [(2,)])
            ended.remove_roles.assert_not_awaited()
        self.guild.fetch_member.side_effect = self.cache.get
        await self.scan()
        self.assertEqual(rows('SELECT * FROM member_boost_events'), [])
        self.assertEqual((self.state(), self.state(B2)), ('retired', 'retired'))

    async def test_offline_unboost_already_satisfied_still_removes_a_later_manual_grant(self):
        await self.start(self.person)
        self.client()
        ended = self.member(at=None)
        await self.scan()
        self.assertEqual(self.state(), 'retired')
        ended.roles.append(self.roles[B1])
        await self.scan()
        # Policy: a manual grant does not exempt a non-booster.
        ended.remove_roles.assert_awaited_once()

    async def test_full_loss_while_offline_and_deterministic_retirement_failure(self):
        await self.start(self.person)
        self.client()
        ended = self.member(at=None, held=[self.roles[B1]])
        with patch.object(ended, 'remove_roles', side_effect=discord.Forbidden(
                NS(status=403, reason='Forbidden'), 'retry later')):
            await self.scan()
        self.assertEqual(self.state(), 'delivered')
        await self.scan()
        self.assertEqual(self.state(), 'retired')
        self.assertEqual(ended.roles, [])

    async def test_ambiguous_removal_verifies_echo_without_suppressing_or_reissuing(self):
        await self.start(self.person)
        ended = self.member(at=None, held=[self.roles[B1]])
        ended.remove_roles.side_effect = TimeoutError('gateway lag')
        await self.cog.on_member_update(self.person, ended)
        self.assertEqual(self.state(), 'removing')
        await self.scan()
        ended.roles.clear()
        await self.scan()
        ended.remove_roles.assert_awaited_once()
        self.assertEqual(self.state(), 'retired')

    async def test_native_rest_null_tag_and_role_tags_block_managed_mutations(self):
        from dashboard.utils.role_validation import compute_role_assignability
        from utils.permissions import check_bot_role_position
        roles = [dict(id=str(GUILD), position=0, permissions='0'),
                 dict(id='100', position=5, permissions=str(1 << 28)),
                 dict(id=str(B1), position=1, permissions='0', tags={'premium_subscriber': None})]
        info = compute_role_assignability(GUILD, roles, {'user': {'id':'55'}, 'roles':['100']})
        self.assertEqual(info['role_map'][str(B1)]['unassignable_reason'], 'managed')
        role = self.roles[B1]
        role.tags = NS(is_premium_subscriber=lambda: True)
        self.assertFalse(check_bot_role_position(self.guild, role)[0])
        role.tags = None
        role.is_premium_subscriber = lambda: True
        self.assertFalse(check_bot_role_position(self.guild, role)[0])

    async def test_level_and_retention_paths_cannot_strip_a_managed_role(self):
        from utils import timed_ownership, level_claims
        m = self.member(at=None, held=[self.roles[B1]])
        self.roles[B1].managed = True
        await timed_ownership.record_role_retention(GUILD, USER, B1, reason='unknown tier')
        stats = await timed_ownership.reconcile_role_retentions(bot=self.bot)
        self.assertEqual(stats['kept'], 1)
        await level_claims.ensure_tables()
        execute("INSERT INTO level_reward_claims (guild_id,user_id,reward_level,reward_ref,track,"
                "status,payload_json,created_at) VALUES(?,?,1,'booster:level','role','fulfilled',?,CURRENT_TIMESTAMP)",
                (GUILD, USER, '{"role_id":8112}'))
        result = await level_claims.strip_booster_roles(m, GUILD, USER)
        self.assertEqual(result['failed'][0][0], B1)
        m.remove_roles.assert_not_awaited()

    async def test_pending_grant_requires_verification_and_survives_cache_loss(self):
        m = self.person
        self.guild.fetch_member.side_effect = TimeoutError('try later')
        await self.start(m)
        self.assertEqual(self.state(), 'pending')
        self.cache.clear()
        self.guild.fetch_member.side_effect = self.cache.get
        self.guild.chunked = False
        self.guild.chunk = AsyncMock()
        result = await self.scan()
        self.assertEqual(result['status'], 'incomplete_members')
        self.assertEqual(rows('SELECT * FROM member_boost_scan_state'), [])
        m.add_roles.assert_not_awaited()
        def complete(cache):
            self.assertTrue(cache)
            self.cache[m.id] = m
            self.guild.chunked = True
        self.guild.chunk.side_effect = complete
        await self.scan()
        m.add_roles.assert_awaited_once()
        self.assertEqual(self.state(), 'delivered')

    async def test_live_messages_do_not_jump_over_a_restart_backfill_gap(self):
        m = self.person
        await self.start(m)
        missed, live = self.message(m, seconds=1), self.message(m, seconds=10)
        async def history(limit, after, oldest_first):
            for message in (missed, live):
                if message.id > after.id:
                    yield message
        live.channel = self.guild.system_channel = NS(id=12, history=history)
        cursor = missed.id - 1
        await boost_ledger._upsert_scan_state(GUILD, 12, cursor, 'ok')
        await self.cog.on_message(live)
        self.assertEqual(rows('SELECT last_scanned_message_id FROM member_boost_scan_state'), [(cursor,)])
        await self.scan()
        await self.scan()
        self.assertEqual(rows('SELECT last_scanned_message_id FROM member_boost_scan_state'), [(live.id,)])
        self.assertEqual(await boost_ledger.get_session_boost_count(GUILD, USER, START), (2, True))
        self.assertCountEqual(m.roles, self.roles.values())
        self.assertEqual(m.add_roles.await_count, 2)

    async def test_confirmed_partial_drop_preserves_lower_tier_colour_and_shared_reward(self):
        m = self.person
        execute("INSERT INTO boost_color_roles(guild_id,role_id,role_name,requires_boost_level) VALUES(?,?,'Blue',1)",
                (GUILD, B2))
        m.premium_subscription_count = 2
        await self.start(m)
        before = NS(premium_since=START, premium_subscription_count=2, roles=list(m.roles))
        m.premium_subscription_count = 1
        await self.cog.on_member_update(before, m)
        self.assertCountEqual(m.roles, self.roles.values())
        m.remove_roles.assert_not_awaited()
        execute('UPDATE boost_config SET boost2_role_id=boost1_role_id')
        await self.cog.on_member_update(before, m)
        m.remove_roles.assert_not_awaited()
        ended = self.member(at=None, held=list(m.roles))
        await self.cog.on_member_update(m, ended)
        self.assertEqual(ended.roles, [])
        self.assertEqual(ended.remove_roles.await_count, 2)

    async def test_disabled_cleanup_and_another_guild_cannot_take_a_reward(self):
        m = self.person
        await self.start(m)
        execute('UPDATE boost_config SET auto_remove_on_unboost=0')
        execute('INSERT INTO boost_config(guild_id,boost1_role_id) VALUES(?,?)', (GUILD+1, B1))
        ended = self.member(at=None, held=list(m.roles))
        await self.cog.on_member_update(m, ended)
        await self.scan()
        ended.remove_roles.assert_not_awaited()
        self.assertEqual(rows('SELECT DISTINCT guild_id FROM member_boost_role_state'), [(GUILD,)])
        self.client()
        self.guild.id = GUILD+1
        other = self.member()
        await self.scan()
        # Each guild evaluates only its own evidence: the second guild grants its
        # own tier-1 reward (the member boosts *it*) and never inherits the first
        # guild's delivery record.
        other.add_roles.assert_awaited_once()
        self.assertEqual(rows('SELECT guild_id,status FROM member_boost_role_state WHERE role_id=? ORDER BY guild_id',
                              (B1,)), [(GUILD, 'delivered'), (GUILD+1, 'delivered')])

    async def test_partial_member_or_reboost_while_waiting_for_vi_cleanup_preserves_state(self):
        from utils import prestige
        execute('INSERT INTO prestige_vi_activations(guild_id,user_id) VALUES(?,?)', (GUILD, USER))
        ended = self.member(at=None)
        for updated in (NS(id=USER), self.person):
            with self.subTest(updated=updated):
                self.guild.fetch_member.side_effect = [ended, updated]
                result = await prestige.handle_vi_full_unboost(self.bot, self.guild, ended)
                self.assertFalse(result['removed'])
                self.assertTrue(await prestige.has_vi_activation(GUILD, USER))

    async def test_unknown_guild_is_not_departure_or_proof_of_unboost(self):
        execute('INSERT INTO prestige_vi_activations(guild_id,user_id) VALUES(?,?)', (GUILD, USER))
        await self.cog.on_message(self.message(self.person, 2))
        self.cache.clear()
        self.guild.fetch_member.side_effect = discord.NotFound(
            NS(status=404, reason='Not Found'), {'code': 10004, 'message': 'Unknown Guild'})
        await self.cog.on_member_remove(self.person)
        await self.cog.on_ready()
        self.assertEqual(rows('SELECT user_id FROM prestige_vi_activations'), [(USER,)])
        self.assertEqual(rows('SELECT user_id FROM member_boost_events'), [(USER,)])

    async def test_colour_cannot_assign_an_exclusive_mvp_role(self):
        execute('INSERT INTO mvp_config(guild_id,mvp_role_id) VALUES (?,?)', (GUILD, B1))
        execute("INSERT INTO boost_color_roles(guild_id,role_id,role_name,requires_boost_level) VALUES(?,?,'Blue',1)",
                (GUILD, B1))
        itx = NS(guild=self.guild, user=self.person, response=NS(send_message=AsyncMock()))
        await Boost.boostcolor.callback(self.cog, itx, str(B1))
        self.assertIn('exclusive MVP', itx.response.send_message.await_args.args[0])
        self.person.add_roles.assert_not_awaited()

    async def test_disabled_or_changed_config_cannot_deliver_stale_work(self):
        await self.cog._sync_rewards(self.guild, self.person, START.isoformat(), new_session=True, deliver=False)
        for change in ('enabled=0', 'enabled=1, boost1_role_id=NULL, boost2_role_id=8112'):
            execute('UPDATE boost_config SET ' + change)
            await self.cog._give_role(self.guild, self.person, B1)
        self.person.add_roles.assert_not_awaited()

    async def test_booster_cannot_compete_with_configured_mvp_role(self):
        execute('INSERT INTO mvp_config(guild_id,mvp_role_id) VALUES (?,?)', (GUILD, B1))
        with redirect_stdout(io.StringIO()) as log:
            await self.start(self.person)
        self.assertIn('conflicts with exclusive MVP role', log.getvalue())
        self.person.add_roles.assert_not_awaited()

    async def test_colour_swap_rechecks_session_and_managed_candidates(self):
        m = self.person
        for rid in self.roles:
            execute('INSERT INTO boost_color_roles(guild_id,role_id,role_name,requires_boost_level) '
                    'VALUES (?,?,?,1)', (GUILD, rid, str(rid)))
        execute('UPDATE boost_config SET boost1_role_id=NULL,boost2_role_id=NULL')
        m.roles = [self.roles[B1]]
        self.roles[B1].managed = True
        itx = NS(guild=self.guild, user=m, response=NS(send_message=AsyncMock()))
        await Boost.boostcolor.callback(self.cog, itx, str(B2))
        self.assertIn('managed', itx.response.send_message.await_args.args[0])
        self.roles[B1].managed = False
        async def unboost(*args, **kwargs):
            m.premium_since = None
        with patch('utils.timed_ownership.role_removal_blocked', side_effect=unboost):
            await Boost.boostcolor.callback(self.cog, itx, str(B2))
        m.add_roles.assert_not_awaited()
        m.remove_roles.assert_not_awaited()

    async def test_rapid_reboost_history_using_current_cached_author_cannot_replay(self):
        old = self.message(self.person, 2)
        await self.cog.on_message(old)
        ended = self.member(at=None, held=self.person.roles)
        await self.cog.on_member_update(self.person, ended)
        later = START + timedelta(seconds=40)
        m = self.member(at=later)
        await self.start(m)
        # discord.py resolves a historical message author through guild.get_member.
        old.author = m
        await boost_ledger.record_boost_system_message(self.guild, old)
        await self.scan()
        await self.cog.on_message(old)
        self.assertEqual(await boost_ledger.get_session_boost_count(GUILD, USER, later), (1, False))
        self.assertEqual(m.roles, [self.roles[B1]])
        await self.cog.on_message(self.message(m, 2))
        self.assertEqual(m.roles, [self.roles[B1], self.roles[B2]])

    async def test_unboost_entitlement_appearing_during_rest_fetch_is_preserved(self):
        await self.start(self.person)
        m = self.member(at=None, held=[self.roles[B1]])
        def becomes_live(uid):
            execute('INSERT INTO twitch_config(guild_id,twitch_username,discord_channel_id,'
                    'give_role_id,discord_user_id,is_live,enabled) VALUES(?,?,?,?,?,1,1)',
                    (GUILD, 'streamer', 4242, B1, USER))
            return m
        self.guild.fetch_member.side_effect = becomes_live
        await self.scan()
        m.remove_roles.assert_not_awaited()
        self.assertEqual(m.roles, [self.roles[B1]])
        self.assertEqual(rows('SELECT is_live FROM twitch_config'), [(1,)])

    async def test_removal_seen_during_pending_preflight_is_restored(self):
        m = self.person
        await self.cog._sync_rewards(self.guild, m, START.isoformat(), new_session=True, deliver=False)
        before = NS(premium_since=START, roles=[self.roles[B1]])
        listeners = []
        async def during_fetch(uid):
            # An independently granted role was already removed by an admin
            # while a pending worker held slot_lock waiting on a REST read.
            listeners.append(asyncio.create_task(self.cog.on_member_update(before, m)))
            await asyncio.wait(listeners, timeout=1)
            return m
        self.guild.fetch_member.side_effect = during_fetch
        await self.cog._give_role(self.guild, m, B1)
        await asyncio.gather(*listeners)
        self.guild.fetch_member.side_effect = self.cache.get
        await self.scan()
        # Policy change: an observed removal of an eligible member's reward is a
        # restore, not a permanent block on delivery.
        self.assertIn(self.roles[B1], m.roles)
        self.assertEqual(self.state(), 'delivered')

    async def test_http_request_timeout_is_retried_not_a_permission_rejection(self):
        # POLICY: 408 is a request timeout, never proof of a permission
        # failure. It is verified and retried, not parked as 'in_flight'.
        m = self.person
        m.add_roles.side_effect = discord.HTTPException(NS(status=408, reason='Request Timeout'), 'timeout')
        await self.start(m)
        self.assertEqual(self.state(), 'pending')
        self.client()
        fresh = self.member()
        await self.scan()
        self.assertEqual(self.state(), 'delivered')
        fresh.add_roles.assert_awaited_once()

    async def test_restart_after_ambiguous_welcome_does_not_reannounce(self):
        # An announcement-only config has no custom role receipt to deduplicate on.
        execute('UPDATE boost_config SET boost1_role_id=NULL,boost2_role_id=NULL,boost2_channel_id=98')
        channel = NS(send=AsyncMock(side_effect=asyncio.CancelledError))

        def reconnect(at):
            self.client()
            self.guild.get_channel = lambda cid: channel if cid == 98 else None
            m = self.member(at=at)
            m.mention, m.display_avatar = '<@8201>', None
            return m

        with self.assertRaises(asyncio.CancelledError):
            await self.start(reconnect(START))
        channel.send.side_effect = None
        same = reconnect(START)
        await self.cog.on_ready()
        await asyncio.gather(self.start(same), self.start(same))
        self.assertEqual(channel.send.await_count, 1)
        later = reconnect(START + timedelta(hours=1))
        await asyncio.gather(self.start(later), self.start(later))
        self.assertEqual(channel.send.await_count, 2)
        self.assertEqual(rows('SELECT * FROM member_boost_role_state'), [])

    async def test_stop_after_applied_add_before_finish_does_not_repeat_on_restart(self):
        m = self.person
        with patch.object(boost_roles, '_finish', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.start(m)
        self.assertEqual(m.roles, [self.roles[B1]])
        self.assertEqual(self.state(), 'in_flight')
        self.client()
        fresh = self.member()  # admin removed before the bot reconnected
        await self.scan()
        await self.start(fresh)
        await self.cog.on_message(self.message(fresh))
        fresh.add_roles.assert_not_awaited()
        self.assertEqual(self.state(), 'in_flight')

    async def test_successful_http_then_admin_removal_is_not_an_uncertain_request(self):
        m = self.person
        async def applied_then_removed(role, reason):
            m.roles.append(role)
            m.roles.remove(role)
        m.add_roles.side_effect = applied_then_removed
        await self.start(m)
        # The HTTP call succeeded, so it is a delivery -- never "uncertain".
        self.assertEqual(self.state(), 'delivered')
        self.client()
        fresh = self.member()
        await self.scan()
        # Policy change: that documented delivery vanished, so the eligible
        # member gets it back instead of staying permanently suppressed.
        self.assertEqual(self.state(), 'delivered')
        fresh.add_roles.assert_awaited_once()

    async def test_delayed_member_remove_with_stale_negative_cache_keeps_live_evidence(self):
        active = self.person
        await self.cog.on_message(self.message(active, 2))
        self.member(at=None)
        self.guild.fetch_member.side_effect = lambda uid: active
        await self.cog.on_member_remove(active)
        self.assertEqual(rows('SELECT boost_delta FROM member_boost_events'), [(2,)])

    async def test_disable_after_claim_before_http_aborts_both_mutations(self):
        import aiosqlite
        commit = aiosqlite.Connection.commit
        m = self.person
        for step in ('in_flight', 'removing'):
            with self.subTest(step=step):
                async def disable(db):
                    await commit(db)
                    if self.state() == step:
                        execute('UPDATE boost_config SET enabled=0')
                if step == 'in_flight':
                    await self.cog._sync_rewards(self.guild, m, START.isoformat(), new_session=True, deliver=False)
                    with patch.object(aiosqlite.Connection, 'commit', disable):
                        await self.cog._give_role(self.guild, m, B1)
                    m.add_roles.assert_not_awaited()
                    self.assertEqual(self.state(), 'pending')
                else:
                    execute('UPDATE boost_config SET enabled=1')
                    await self.scan()
                    self.assertEqual(self.state(), 'delivered')
                    ended = self.member(at=None, held=[self.roles[B1]])
                    with patch.object(aiosqlite.Connection, 'commit', disable):
                        await self.scan()
                    ended.remove_roles.assert_not_awaited()
                    self.assertEqual(self.state(), 'delivered')

    async def test_full_unboost_respects_live_independent_button_and_select_claims(self):
        await self.cog.on_message(self.message(self.person, 2))
        execute('INSERT INTO reaction_roles(guild_id,channel_id,message_id,role_id,booster_only) '
                'VALUES(?,12,21,?,0)', (GUILD, B1))
        sid = execute("INSERT INTO reaction_role_selects(guild_id,channel_id,message_id,custom_id) "
                      "VALUES(?,12,22,'panel')", (GUILD,))
        execute("INSERT INTO reaction_role_select_options(select_id,message_id,role_id,label,booster_only) "
                "VALUES(?,22,?,'choice',0)", (sid, B2))
        for rid, mid in ((B1,21), (B2,22)):
            execute('INSERT INTO reaction_role_expiry(guild_id,user_id,role_id,message_id,expires_at) '
                    "VALUES(?,?,?,?,'2099-01-01T00:00:00+00:00')", (GUILD, USER, rid, mid))
        m = self.member(at=None, held=self.person.roles)
        await self.cog.on_member_update(self.person, m)
        await self.scan()
        m.remove_roles.assert_not_awaited()
        self.assertEqual(rows('SELECT COUNT(*) FROM reaction_role_expiry'), [(2,)])
        # Expired evidence and a Booster-only panel must not count as independent.
        execute("UPDATE reaction_role_expiry SET expires_at='2001-01-01' WHERE role_id=?", (B1,))
        execute('UPDATE reaction_role_select_options SET booster_only=1 WHERE role_id=?', (B2,))
        await self.scan()
        self.assertEqual(m.roles, [])

    async def test_preupgrade_skew_row_is_preserved_but_is_not_tier_evidence(self):
        older = self.message(self.person, 2, seconds=-30)
        execute('INSERT INTO member_boost_events VALUES (?,?,?,?,?,?)',
                (GUILD, USER, older.id, 2, START.isoformat(), older.created_at.isoformat()))
        await self.start(self.person)
        summary = (await self.scan())['booster_summary']
        self.assertEqual(self.person.roles, [self.roles[B1]])
        self.assertEqual(summary['unknown_history_user_ids'], [USER])
        await self.cog.on_message(self.message(self.person))
        self.assertEqual(await boost_ledger.get_session_boost_count(GUILD, USER, START), (1, False))
        self.assertEqual(rows('SELECT COUNT(*) FROM member_boost_events'), [(2,)])
        await self.cog.on_message(self.message(self.person, seconds=3))
        self.assertEqual(self.person.roles, [self.roles[B1], self.roles[B2]])


if __name__ == '__main__':
    unittest.main(verbosity=2)
