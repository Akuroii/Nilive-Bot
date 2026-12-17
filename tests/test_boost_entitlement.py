"""Booster role entitlement matrix: ELIGIBLE / INELIGIBLE / UNKNOWN.

Real cog, ledger and history scanner; Discord is a local double with
discord.py's shape (no per-member boost count).

    python tests/test_boost_entitlement.py
"""
import asyncio
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update({
    "DATABASE_PATH": os.path.join(tempfile.mkdtemp(prefix="boost-ent-"), "s.db"),
    "NERO_ENVIRONMENT": "production", "OWNER_ID": "704453350384730237",
    "SECRET_KEY": "f" * 48, "DISCORD_TOKEN": "M" * 24 + "." + "A" * 6 + "." + "B" * 27,
})

import aiosqlite  # noqa: E402
import discord  # noqa: E402

import database  # noqa: E402
from cogs.boost import Boost  # noqa: E402
from utils import boost_roles  # noqa: E402
from utils.boost_ledger import ensure_boost_ledger_tables  # noqa: E402

GUILD, CHANNEL = 1413528046785101865, 900000000000000010
NATIVE, AURA, C1, C2, ONE = 101, 102, 201, 202, 103
START = datetime.now(timezone.utc) - timedelta(days=3)


class Role:
    def __init__(self, rid, position=10, managed=False):
        self.id, self.name, self.position, self.managed = rid, str(rid), position, managed


class Member:
    def __init__(self, guild, uid, since, roles):
        self.guild, self.id, self.premium_since = guild, uid, since
        self.roles, self.added, self.removed = list(roles), [], []
        self.mention, self.display_avatar, self.fail = f"<@{uid}>", None, None

    async def add_roles(self, role, reason=None):
        self.added.append(role.id)
        self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        self.removed.append(role.id)
        if self.fail:
            raise self.fail
        self.roles.remove(role)


class Channel:
    id, name = CHANNEL, "system"

    def __init__(self):
        self.messages = []

    async def history(self, limit=100, after=None, oldest_first=True):
        for m in sorted(self.messages, key=lambda m: m.id):
            if after is None or m.id > after.id:
                yield m

    async def send(self, **kw):
        pass


class Members(dict):
    def __iter__(self):
        return iter(list(self.values()))


class Guild:
    def __init__(self):
        self.id, self.name, self.chunked, self.unavailable = GUILD, "g", True, False
        self.premium_subscription_count, self.owner_id = 14, 0
        self.roles = {r.id: r for r in (Role(NATIVE, 5, True), Role(AURA), Role(C1), Role(C2), Role(ONE))}
        self.me = NS(top_role=Role(1, 100), guild_permissions=NS(manage_roles=True, administrator=False))
        self.members, self.down = Members(), False
        self.system_channel, self.system_channel_id = Channel(), CHANNEL
        self.fetches = 0

    def get_role(self, rid):
        return self.roles.get(rid)

    def get_member(self, uid):
        return self.members.get(uid)

    def get_channel(self, cid):
        return self.system_channel if cid == CHANNEL else None

    async def fetch_member(self, uid):
        self.fetches += 1
        if self.down:
            raise TimeoutError("api down")
        return self.members[uid]


async def sql(query, args=()):
    async with aiosqlite.connect(database.DB_PATH) as db:
        rows = await (await db.execute(query, args)).fetchall()
        await db.commit()
        return rows


class Entitlement(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await database.init_db()
        await ensure_boost_ledger_tables()
        for table in ("boost_config", "boost_color_roles", "member_boost_events",
                      "member_boost_scan_state", "member_boost_role_state",
                      "reaction_roles", "reaction_role_expiry", "role_retention_obligations"):
            if await sql("SELECT 1 FROM sqlite_master WHERE name=?", (table,)):
                await sql(f"DELETE FROM {table}")
        await sql("INSERT INTO boost_config(guild_id,boost1_role_id,boost2_role_id,enabled,"
                  "auto_remove_on_unboost) VALUES(?,?,?,1,1)", (GUILD, NATIVE, AURA))
        for rid, level in ((C1, 1), (C2, 2)):
            await sql("INSERT INTO boost_color_roles(guild_id,role_id,role_name,requires_boost_level)"
                      " VALUES(?,?,?,?)", (GUILD, rid, str(rid), level))
        self.guild = Guild()
        self.restart()
        self.n = 0

    def restart(self):
        self.cog = Boost(NS(guilds=[self.guild], get_guild=lambda g: self.guild, user=None))

        async def noop(member):
            pass
        self.cog._reconcile_prestige = noop

    def member(self, *roles, since=START, uid=5001):
        m = self.guild.members[uid] = Member(
            self.guild, uid, since, [self.guild.roles[r] for r in roles])
        return m

    def boost(self, m, count=1):
        """`count` boost system messages, as Discord posts them."""
        for _ in range(count):
            self.n += 1
            at = m.premium_since + timedelta(seconds=self.n)
            self.guild.system_channel.messages.append(NS(
                guild=self.guild, author=m, content="1", created_at=at,
                id=discord.utils.time_snowflake(at) + self.n,
                type=discord.MessageType.premium_guild_subscription))

    async def scan(self):
        return await self.cog.reconcile_guild_boost_ledger(self.guild)

    def held(self, m):
        return {r.id for r in m.roles}

    async def update(self, m, before_roles):
        before = NS(id=m.id, premium_since=m.premium_since,
                    roles=[self.guild.roles[r] for r in before_roles])
        await self.cog.on_member_update(before, m)

    async def status(self, m):
        return [r[0] for r in await sql(
            "SELECT status FROM member_boost_role_state WHERE user_id=? AND role_id=?", (m.id, AURA))]

    # -- eligible --------------------------------------------------------
    async def test_eligible_holder_is_untouched(self):  # 1, 5, 14
        m = self.member(AURA, C1, C2)
        self.boost(m, 2)
        await self.scan()
        await self.scan()
        self.assertEqual(self.held(m), {AURA, C1, C2})
        self.assertEqual((m.added, m.removed), ([], []))

    async def test_eligible_new_session_is_granted(self):  # 2, 10
        m = self.member()
        before = NS(id=m.id, premium_since=None, roles=[])
        await self.cog.on_member_update(before, m)
        self.boost(m, 2)
        for message in self.guild.system_channel.messages:
            await self.cog.on_message(message)
        await self.scan()
        self.assertEqual(m.added.count(AURA), 1)
        self.assertIn(AURA, self.held(m))

    # -- ineligible ------------------------------------------------------
    async def test_verified_one_boost_loses_tier_two_roles(self):  # 3, 7, 13
        m = self.member(AURA, C1, C2)
        self.boost(m, 1)
        await self.scan()
        self.assertEqual(self.held(m), {C1})

    async def test_non_booster_loses_everything_without_ledger(self):  # 4, 7
        m = self.member(AURA, C1, C2, since=None)
        await self.scan()
        self.assertEqual(self.held(m), set())

    async def test_manual_add_to_non_booster_is_removed_by_event(self):  # 6
        m = self.member(AURA, C2, since=None)
        await self.update(m, [])
        self.assertEqual(self.held(m), set())

    async def test_manual_add_to_one_boost_member_is_removed_by_event(self):  # 6
        m = self.member()
        self.boost(m, 1)
        await self.scan()
        m.roles.append(self.guild.roles[AURA])
        await self.update(m, [])
        self.assertNotIn(AURA, self.held(m))

    async def test_disabled_auto_remove_is_respected(self):
        await sql("UPDATE boost_config SET auto_remove_on_unboost=0")
        m = self.member(AURA, C2, since=None)
        await self.scan()
        self.assertEqual(self.held(m), {AURA, C2})

    # -- unknown ---------------------------------------------------------
    async def test_no_evidence_is_unknown(self):  # 8
        m = self.member(AURA, C2)
        await self.scan()
        await self.update(m, [])
        self.assertEqual(self.held(m), {AURA, C2})
        self.assertEqual((m.added, m.removed, await self.status(m)), ([], [], []))

    async def test_one_message_without_readable_history_is_unknown(self):  # 8, 24
        m = self.member(AURA)
        self.boost(m, 1)
        self.guild.system_channel_id = self.guild.system_channel = None
        await self.scan()
        self.assertIn(AURA, self.held(m))

    async def test_very_new_session_waits_before_judging(self):  # 10
        m = self.member(AURA, since=datetime.now(timezone.utc) - timedelta(seconds=30))
        self.boost(m, 1)
        await self.scan()
        self.assertIn(AURA, self.held(m))
        self.boost(m, 1)
        await self.scan()
        self.assertEqual((self.held(m), m.removed), ({AURA}, []))

    async def test_incomplete_cache_is_not_destructive(self):  # 23
        m = self.member(AURA)
        self.boost(m, 1)

        async def chunk(cache=True):
            pass
        self.guild.chunked, self.guild.chunk = False, chunk
        await self.scan()
        self.assertIn(AURA, self.held(m))

    async def test_fetch_failure_then_recovery(self):  # 22, 24
        m = self.member(AURA, since=None)
        self.guild.down = True
        for _ in range(5):
            await self.scan()
        self.assertEqual((m.removed, self.guild.fetches), ([], 1))  # backed off
        self.guild.down = False
        boost_roles._backoff.clear()
        await self.scan()
        self.assertEqual(self.held(m), set())

    # -- shared, native, independent ---------------------------------------
    async def test_shared_tier_role_and_native_role(self):  # 15, 16
        await sql("UPDATE boost_config SET boost1_role_id=?, boost2_role_id=?", (ONE, ONE))
        m = self.member(ONE, NATIVE)
        self.boost(m, 1)
        await self.scan()
        self.assertEqual(self.held(m), {ONE, NATIVE})
        await sql("UPDATE boost_config SET boost1_role_id=?, boost2_role_id=?", (AURA, NATIVE))
        n = self.member(NATIVE, since=None, uid=5002)
        await self.scan()
        self.assertEqual((self.held(n), n.removed, n.added), ({NATIVE}, [], []))

    async def test_independent_entitlement_protects(self):  # 17
        await sql("INSERT INTO reaction_roles(guild_id,channel_id,message_id,role_id,booster_only)"
                  " VALUES(?,1,2,?,0)", (GUILD, AURA))
        await sql("INSERT INTO reaction_role_expiry(guild_id,user_id,role_id,message_id,expires_at)"
                  " VALUES(?,5001,?,2,'2099-01-01T00:00:00+00:00')", (GUILD, AURA))
        m = self.member(AURA, since=None)
        await self.scan()
        await self.scan()
        self.assertEqual((self.held(m), m.removed), ({AURA}, []))

    # -- events ------------------------------------------------------------
    async def delivered(self):
        m = self.member()
        self.boost(m, 2)
        await self.scan()
        await self.cog._sync_rewards(self.guild, m, START.isoformat(), new_session=True)
        self.assertIn(AURA, self.held(m))
        return m

    async def test_duplicate_events_are_idempotent(self):  # 20
        m = self.member(AURA, C2, since=None)
        for _ in range(3):
            await self.update(m, [])
            await self.scan()
        self.assertEqual(sorted(m.removed), sorted([AURA, C2]))
        self.assertEqual(m.added, [])

    async def test_real_removal_is_echoed_and_not_suppressed(self):  # 18
        m = self.member(AURA)
        self.boost(m, 1)
        await self.scan()  # Nero removes it
        self.assertNotIn(AURA, self.held(m))
        self.boost(m, 1)
        await self.scan()  # late second message: re-granted
        self.assertIn(AURA, self.held(m))
        current = m.roles
        m.roles = [r for r in current if r.id != AURA]  # cache at the old echo
        await self.update(m, [AURA])
        m.roles = current
        await self.scan()
        self.assertNotIn("suppressed", await self.status(m))
        self.assertIn(AURA, self.held(m))

    async def test_human_removal_of_delivered_role_is_restored(self):  # 19
        # A confirmed-delivered reward stripped by someone other than Nero,
        # from a still-eligible member, must be restored -- see the
        # production Infinity Aura bug this supersedes the old
        # suppress-forever behavior for.
        m = await self.delivered()
        m.roles = [r for r in m.roles if r.id != AURA]
        await self.update(m, [AURA])
        await self.scan()
        await self.scan()
        self.assertIn(AURA, self.held(m))
        self.assertEqual(await self.status(m), ["delivered"])

    # -- retry, restart, load ----------------------------------------------
    async def test_failed_then_successful_removal(self):  # 21
        m = self.member(AURA, since=None)
        m.fail = TimeoutError("unknown result")
        for _ in range(4):
            await self.scan()
        self.assertEqual(m.removed, [AURA])  # backed off
        m.fail = None
        boost_roles._backoff.clear()
        await self.scan()
        self.assertEqual(self.held(m), set())

    async def test_restart_finishes_pending_removal(self):  # 12, 25
        m = self.member(AURA)
        self.boost(m, 1)
        m.fail = TimeoutError("unknown result")
        await self.scan()
        m.fail = None
        self.restart()
        await self.scan()
        self.assertNotIn(AURA, self.held(m))

    async def test_many_members_bounded_and_once(self):  # 26
        active, peak = 0, 0
        members = [self.member(AURA, since=None, uid=6000 + i) for i in range(30)]
        for m in members:
            async def slow(role, reason=None, m=m):
                nonlocal active, peak
                active, peak = active + 1, max(peak, active + 1)
                await asyncio.sleep(0.02)
                m.removed.append(role.id)
                m.roles.remove(role)
                active -= 1
            m.remove_roles = slow
        await asyncio.gather(*(self.update(m, []) for m in members for _ in range(2)))
        self.assertLessEqual(peak, 4)
        self.assertTrue(all(m.removed == [AURA] for m in members))


if __name__ == "__main__":
    unittest.main()
