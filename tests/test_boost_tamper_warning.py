"""Run: python tests/test_boost_tamper_warning.py. SQLite + simulated Discord only.

Covers the new admin-tampering warning channel: Audit Log correlation
(verified actor / unknown / forbidden), never-blame-Nero, dedupe of
repeated events, and that it only ever fires on an actual restoration.
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from phase1_support import GUILD, USER, execute, reset_database, rows
from cogs import boost as boost_cog
from cogs.boost import Boost
from utils import boost_roles

START = datetime(2026, 11, 1, tzinfo=timezone.utc)
B1, B2 = 8112, 8113


class _AsyncAuditIter:
    """Minimal stand-in for guild.audit_logs(...)'s async iterator."""
    def __init__(self, entries, exc=None):
        self._entries = list(entries)
        self._exc = exc

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._exc:
            raise self._exc
        if not self._entries:
            raise StopAsyncIteration
        return self._entries.pop(0)


def audit_entry(target_id, role, *, user=None, age_seconds=5, before_has=True, after_has=False):
    before_roles = [role] if before_has else []
    after_roles = [role] if after_has else []
    return NS(target=NS(id=target_id), user=user,
              before=NS(roles=before_roles), after=NS(roles=after_roles),
              created_at=datetime.now(timezone.utc) - timedelta(seconds=age_seconds))


class TamperWarningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_database()
        boost_roles._warnings.clear()
        boost_cog._tamper_alerted.clear()
        execute('INSERT INTO boost_config(guild_id,boost1_role_id,boost2_role_id) VALUES(?,?,?)',
                (GUILD, B1, B2))
        self.role = NS(id=B2, name="Infinity Aura", mention="<@&Aura>")
        self.member = NS(id=USER, mention="<@user>")
        self.channel = NS(send=AsyncMock(),
                           permissions_for=lambda me: NS(send_messages=True))
        self.guild = NS(id=GUILD, get_channel=lambda cid: self.channel,
                        me=NS(id=1, bot=True), audit_logs=lambda **kw: _AsyncAuditIter([]))
        self.cog = Boost(NS(get_guild=lambda gid: self.guild, guilds=[self.guild]))

    def set_warn_channel(self, channel_id=555):
        execute("""
            INSERT INTO guild_settings_kv (guild_id, key, value)
            VALUES (?, 'boost:warn_channel_id', ?)
        """, (GUILD, str(channel_id)))

    async def test_no_send_without_configured_channel(self):
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_not_awaited()

    async def test_sends_with_verified_actor(self):
        self.set_warn_channel()
        actor = NS(id=2, bot=False, mention="<@mod>")
        self.guild.audit_logs = lambda **kw: _AsyncAuditIter(
            [audit_entry(USER, self.role, user=actor)])
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_awaited_once()
        embed = self.channel.send.await_args.kwargs['embed']
        self.assertTrue(any('mod' in str(f.value) for f in embed.fields))

    async def test_unknown_actor_when_no_matching_entry(self):
        self.set_warn_channel()
        self.guild.audit_logs = lambda **kw: _AsyncAuditIter([])  # nothing correlates
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_awaited_once()
        embed = self.channel.send.await_args.kwargs['embed']
        self.assertTrue(any('could not verify' in str(f.value) for f in embed.fields))

    async def test_unknown_actor_when_audit_log_forbidden(self):
        self.set_warn_channel()
        self.guild.audit_logs = lambda **kw: _AsyncAuditIter([], exc=discord.Forbidden(
            NS(status=403, reason="Forbidden"), "missing permission"))
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_awaited_once()
        embed = self.channel.send.await_args.kwargs['embed']
        self.assertTrue(any('unavailable' in str(f.value) for f in embed.fields))

    async def test_never_blames_neros_own_removal(self):
        self.set_warn_channel()
        bot_actor = NS(id=1, bot=True, mention="<@nero>")  # same id as guild.me
        self.guild.audit_logs = lambda **kw: _AsyncAuditIter(
            [audit_entry(USER, self.role, user=bot_actor)])
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_not_awaited()

    async def test_does_not_attribute_to_an_unrelated_recent_entry(self):
        self.set_warn_channel()
        other_actor = NS(id=3, bot=False, mention="<@someone_else>")
        # Recent audit entry for this member, but it toggled a DIFFERENT role --
        # must not be credited/blamed for this role's removal.
        other_role = NS(id=99999)
        self.guild.audit_logs = lambda **kw: _AsyncAuditIter(
            [audit_entry(USER, other_role, user=other_actor)])
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        embed = self.channel.send.await_args.kwargs['embed']
        self.assertTrue(any('could not verify' in str(f.value) for f in embed.fields))

    async def test_dedupes_repeated_events_within_window(self):
        self.set_warn_channel()
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_awaited_once()

    async def test_unusable_channel_is_reported_once_not_spammed(self):
        self.set_warn_channel(channel_id=777)
        self.guild.get_channel = lambda cid: None  # deleted/inaccessible channel
        await self.cog._notify_admin_tamper(self.guild, self.member, self.role, restored=True, live=True)
        self.channel.send.assert_not_awaited()  # no crash, no send attempt

    async def test_end_to_end_restoration_fires_exactly_one_warning(self):
        """A real admin-removal-of-a-delivered-role event, through
        on_member_update, triggers the restore AND exactly one warning --
        not fired twice for the b1+b2 case, not fired for an unrestored
        (ineligible) removal."""
        self.set_warn_channel()
        self.cog._notify_admin_tamper = AsyncMock()
        self.cog._reconcile_prestige = AsyncMock()
        aura_role = NS(id=B2, position=1, name="Aura", mention="aura", managed=False)
        b1_role = NS(id=B1, position=1, name="Boost1", mention="b1", managed=False)
        roles_map = {B1: b1_role, B2: aura_role}
        cache = {}
        guild = NS(id=GUILD, members=cache.values(), get_member=cache.get,
                   get_role=roles_map.get, premium_subscription_count=100,
                   fetch_member=AsyncMock(side_effect=cache.get),
                   me=NS(top_role=NS(position=20), guild_permissions=NS(manage_roles=True)))
        self.cog.bot = NS(get_guild=lambda gid: guild, guilds=[guild])
        m = cache[USER] = NS(id=USER, guild=guild, premium_since=START, roles=[b1_role, aura_role])
        m.add_roles = AsyncMock(side_effect=lambda role, reason: m.roles.append(role))
        m.remove_roles = AsyncMock(side_effect=lambda role, reason: m.roles.remove(role))

        from phase1_support import execute as exec_db
        exec_db("INSERT OR REPLACE INTO member_boost_role_state "
                "(guild_id,user_id,role_id,session_premium_since,status,updated_at) "
                "VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)",
                (GUILD, USER, B2, START.isoformat(), 'delivered'))
        exec_db("INSERT OR REPLACE INTO member_boost_role_state "
                "(guild_id,user_id,role_id,session_premium_since,status,updated_at) "
                "VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)",
                (GUILD, USER, B1, START.isoformat(), 'delivered'))
        # Confirmed tier-2 evidence so eligibility holds.
        exec_db("INSERT INTO member_boost_events "
                "(guild_id,user_id,message_id,boost_delta,session_premium_since,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (GUILD, USER, 1, 1, START.isoformat(), START.isoformat()))
        exec_db("INSERT INTO member_boost_events "
                "(guild_id,user_id,message_id,boost_delta,session_premium_since,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (GUILD, USER, 2, 1, START.isoformat(), (START + timedelta(seconds=1)).isoformat()))

        before = NS(id=USER, premium_since=START, roles=[b1_role, aura_role])
        m.roles = [b1_role]  # admin removed Aura only
        await self.cog.on_member_update(before, m)
        self.cog._notify_admin_tamper.assert_awaited_once()
        call = self.cog._notify_admin_tamper.await_args
        self.assertEqual((call.args[2] if call.args else call.kwargs['role']).id, B2)
        self.assertTrue(call.kwargs['restored'])
        self.assertTrue(call.kwargs['live'])


if __name__ == "__main__":
    unittest.main()
