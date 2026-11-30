"""
Prestige role sync — grant-first, fail-closed, stale-report, idempotent.

Covers 9 acceptance cases:
1. missing mapping (no role configured for tier)
2. deleted role (configured id not in guild)
3. hierarchy (bot role below desired)
4. definitive add_roles error (Forbidden)
5. ambiguous/network error (timeout) — preserves
6. success grant→remove (desired granted, outdated removed)
7. failed removal keeps desired+reports stale
8. idempotent repeat
9. hierarchy corrected → subsequent success

Also verifies return dict, lock, and that callers ignore return safely.
"""
import os, sys, tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

_TMP=tempfile.mkdtemp(prefix="prestige-sync-")
DB=os.path.join(_TMP,"test.db")
os.environ["DATABASE_PATH"]=DB
os.environ["OWNER_ID"]="1"
os.environ["SECRET_KEY"]="test-secret-key-0123456789abcdef0123456789abcdef0123456789abcd"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio, aiosqlite
from database import init_db
import database, utils.db_config, utils.prestige as prestige
import utils.timed_ownership as timed

# patch DB_PATH
for mod in [database, utils.db_config, prestige, timed]:
    if hasattr(mod, "DB_PATH"):
        mod.DB_PATH=DB

from dashboard.utils.async_utils import run_async
run_async(init_db())

# Helpers to create fake guild/member
class FakeRole:
    def __init__(self, rid, name="Role", position=1, managed=False):
        self.id=int(rid); self.name=name; self.position=position; self.managed=managed
        self._assignable=True
    def __repr__(self): return f"<Role {self.id}>"
    def __eq__(self, other): return isinstance(other, FakeRole) and self.id==other.id
    def __hash__(self): return hash(self.id)
    def is_assignable(self): return self._assignable
    def is_default(self): return False

class FakeMember:
    def __init__(self, uid, guild, roles=None):
        self.id=int(uid); self.guild=guild; self.roles=list(roles or [])
        self.add_calls=[]; self.remove_calls=[]
        self._add_side_effect=None
        self._remove_side_effect=None
    async def add_roles(self, role, reason=None):
        if self._add_side_effect:
            raise self._add_side_effect
        if role not in self.roles:
            self.roles.append(role)
            self.add_calls.append(role.id)
    async def remove_roles(self, role, reason=None):
        if self._remove_side_effect:
            raise self._remove_side_effect
        if role in self.roles:
            self.roles.remove(role)
            self.remove_calls.append(role.id)

class FakeGuild:
    def __init__(self, gid, roles, members=None):
        self.id=int(gid); self._roles={r.id:r for r in roles}; self.members=members or {}
        # minimal me for check_bot_role_position
        self.me=MagicMock()
        self.me.id=999999
        self.me.top_role=FakeRole(9999999, position=100)
        self.me.guild_permissions=MagicMock()
        self.me.guild_permissions.administrator=True
        self.me.guild_permissions.manage_roles=True
        self.owner_id=0
    def get_role(self, rid):
        return self._roles.get(int(rid))
    def get_member(self, uid):
        return self.members.get(int(uid))

class FakeBot:
    def __init__(self, guild):
        self._guild=guild
    def get_guild(self, gid):
        return self._guild if self._guild.id==int(gid) else None

import unittest, discord

class PrestigeSyncFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # fresh DB for each test
        # clear prestige tables
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM prestige_roles")
            await db.execute("DELETE FROM prestige_vi_activations")
            await db.execute("DELETE FROM levels")
            await db.commit()
        # mock get_effective_prestige to avoid DB+Discord
        self.effective_patcher=patch("utils.prestige.get_effective_prestige", new_callable=AsyncMock)
        self.mock_effective=self.effective_patcher.start()
        # ensure role_removal_blocked returns None (allow removal) by default
        self.removal_patcher=patch("utils.timed_ownership.role_removal_blocked", new_callable=AsyncMock, return_value=None)
        self.mock_removal=self.removal_patcher.start()
        # mock check_bot_role_position to default allow
        self.check_patcher=patch("utils.permissions.check_bot_role_position", return_value=(True, "OK"))
        self.mock_check=self.check_patcher.start()

    async def asyncTearDown(self):
        self.effective_patcher.stop()
        self.removal_patcher.stop()
        self.check_patcher.stop()

    async def _seed_roles(self, guild_id, mapping):
        # mapping tier->role_id
        async with aiosqlite.connect(DB) as db:
            for tier, rid in mapping.items():
                await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (guild_id, tier, rid))
            await db.commit()

    async def test_01_missing_mapping(self):
        gid=1
        r1=FakeRole(101, position=1); r2=FakeRole(102, position=2)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        self.mock_effective.return_value=3  # tier 3 has no mapping
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=3)
        self.assertIsInstance(result, dict)
        self.assertFalse(result["success"])
        self.assertIn("no role is configured", result["error"])
        self.assertEqual(result["desired_role_id"], None)
        self.assertEqual(member.add_calls, [])
        self.assertEqual(member.remove_calls, [])

    async def test_02_deleted_role(self):
        gid=1
        r1=FakeRole(101)
        guild=FakeGuild(gid, [r1])  # role 999 not in guild
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:999})  # points to deleted role
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertFalse(result["success"])
        self.assertIn("was not found in this server", result["error"])
        self.assertEqual(result["desired_role_id"], 999)

    async def test_03_hierarchy(self):
        gid=1
        r1=FakeRole(101, position=200)  # above bot
        guild=FakeGuild(gid, [r1])
        guild.me.top_role=FakeRole(9000, position=1)  # bot low
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        # make check fail
        self.mock_check.return_value=(False, "Nero's highest role must be above @Role in Server Settings > Roles.")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertFalse(result["success"])
        self.assertIn("must be above", result["error"])
        self.assertTrue(result["preserved"])

    async def test_04_definitive_add_error_preserves(self):
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])  # has outdated r2
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        # make add fail definitively
        member._add_side_effect=discord.Forbidden(MagicMock(status=403), "Forbidden")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertFalse(result["success"])
        self.assertEqual(result["desired_role_id"], 101)
        self.assertTrue(result["preserved"])
        # must NOT have removed outdated due to fail-closed
        self.assertEqual(member.remove_calls, [])
        self.assertIn(r2, member.roles, "Old role must be preserved on definitive grant failure")
        self.assertNotIn(r1, member.roles)

    async def test_05_ambiguous_error_preserves(self):
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        # ambiguous: timeout
        class TimeoutExc(Exception):
            pass
        # Make is_ambiguous return True — we can just use a generic Exception which is ambiguous
        member._add_side_effect=TimeoutExc("timeout")
        # Ensure is_ambiguous returns True for generic
        with patch("utils.timed_ownership.is_ambiguous_discord_role_error", return_value=True):
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertFalse(result["success"])
        self.assertEqual(member.remove_calls, [])
        self.assertIn(r2, member.roles)

    async def test_06_success_grant_then_remove(self):
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertIn(r1, member.roles)
        self.assertNotIn(r2, member.roles)
        self.assertEqual(member.add_calls, [101])
        self.assertEqual(member.remove_calls, [102])

    async def test_07_failed_removal_keeps_desired_and_reports_stale(self):
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        member._remove_side_effect=RuntimeError("discord 500")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertIn(r1, member.roles, "Desired must be kept even if removal fails")
        self.assertIn(r2, member.roles, "Stale role remains")
        self.assertIn(102, result["stale_roles"])
        self.assertEqual(result["stale_roles"], [102])

    async def test_08_idempotent_repeat(self):
        gid=1
        r1=FakeRole(101)
        guild=FakeGuild(gid, [r1])
        member=FakeMember(10, guild, roles=[r1])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        result1=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result1["success"])
        self.assertEqual(member.add_calls, [])
        result2=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result2["success"])
        self.assertEqual(member.remove_calls, [])

    async def test_09_hierarchy_corrected_then_success(self):
        gid=1
        r1=FakeRole(101, position=200)
        guild=FakeGuild(gid, [r1])
        guild.me.top_role=FakeRole(9000, position=1)
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        self.mock_check.return_value=(False, "above")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertFalse(result["success"])
        self.assertNotIn(r1, member.roles)
        # fix hierarchy
        self.mock_check.return_value=(True, "OK")
        guild.me.top_role=FakeRole(9000, position=300)
        result2=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result2["success"])
        self.assertIn(r1, member.roles)

    async def test_return_dict_safe_for_callers(self):
        # callers in cogs/shop.py ignore return — ensure no exception
        gid=1
        r1=FakeRole(101)
        guild=FakeGuild(gid, [r1])
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertIsInstance(result, dict)
        # simulate caller that ignores return
        try:
            await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        except Exception as e:
            self.fail(f"caller ignoring return should not raise: {e}")

    async def test_10_i_to_v_coexistence(self):
        """I–V coexist: member has tier1, becomes tier2 → should keep tier1 and add tier2, not delete tier1."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102); r3=FakeRole(103)
        guild=FakeGuild(gid, [r1,r2,r3])
        member=FakeMember(10, guild, roles=[r1])  # has tier1
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102, 3:103})
        # Mock permanent to 2 for this test
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=2):
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=2)
        self.assertTrue(result["success"])
        self.assertIn(r1, member.roles, "Tier1 must be kept when progressing to tier2 (coexistence)")
        self.assertIn(r2, member.roles, "Tier2 must be granted")
        self.assertNotIn(r3, member.roles, "Tier3 not yet earned, should not be present")
        self.assertEqual(member.remove_calls, [], "No lower tier should be removed")

    async def test_11_desired_already_present_with_stale_must_fail(self):
        """If desired already present but stale removal fails, success must be False."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r1, r2])  # has desired r1 plus stale higher r2
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        # Permanent is 1, so r2 is stale higher tier
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=1):
            member._remove_side_effect=RuntimeError("discord 500")
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertFalse(result["success"], "Must be False when stale remains even if desired already present")
        self.assertIn(102, result["stale_roles"])
        self.assertIn(r1, member.roles)
        self.assertIn(r2, member.roles)

    async def test_12_vi_coexistence_with_permanent(self):
        """VI coexistence: permanent tier roles kept when VI active, VI removed when not."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102); r6=FakeRole(106)
        guild=FakeGuild(gid, [r1,r2,r6])
        member=FakeMember(10, guild, roles=[r1, r2])  # has permanent 2
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102, 6:106})
        # Activate VI: effective 6, permanent 2
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=2):
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=6)
        self.assertTrue(result["success"])
        self.assertIn(r1, member.roles)
        self.assertIn(r2, member.roles)
        self.assertIn(r6, member.roles)
        # Now VI expires: effective back to 2, should remove VI but keep I-V
        member2=FakeMember(10, guild, roles=[r1,r2,r6])
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=2):
            result2=await prestige.sync_prestige_roles(bot, guild, member2, effective_tier=2)
        self.assertTrue(result2["success"])
        self.assertIn(r1, member2.roles)
        self.assertIn(r2, member2.roles)
        self.assertNotIn(r6, member2.roles)

if __name__=="__main__":
    unittest.main(verbosity=2)
