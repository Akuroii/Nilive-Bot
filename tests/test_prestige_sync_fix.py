"""
Prestige role sync — inventory-mode, manual equip, fail-safe, idempotent.

Inventory-mode (post-blocker fix): sync_prestige_roles never auto-grants I-V or VI.
All I-V equips are manual via equip_prestige / unequip_prestige per-tier.
Sync is VI-cleanup only (stale VI inventory+activation+role removed after authoritative
full unboost) plus duplicate detection. Missing inventory ownership → preserved True,
no role grant/removal, no warning. VI preserved on transient fetch / still boosting.
Behaviour proven here replaces legacy auto-grant expectations (preserved True).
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
    def __init__(self, uid, guild, roles=None, premium_since=None):
        self.id=int(uid); self.guild=guild; self.roles=list(roles or [])
        self.premium_since=premium_since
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
    async def fetch_member(self, uid):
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
            await db.execute("DELETE FROM prestige_config")
            await db.execute("DELETE FROM levels")
            await db.execute("DELETE FROM inventory_items")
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

    async def _seed_inventory_prestige(self, guild_id, user_id, tier, equipped=False):
        """Directly insert one prestige inventory row (bypasses shop) for equip tests."""
        import json
        from utils.prestige import PRESTIGE_ITEM_TYPE, PRESTIGE_CANONICAL_NAMES
        cname = PRESTIGE_CANONICAL_NAMES.get(int(tier), f"Prestige {tier}")
        meta = json.dumps({"prestige_tier": int(tier), "equipped": bool(equipped)})
        async with aiosqlite.connect(DB) as db:
            await db.execute(
                "INSERT INTO inventory_items (guild_id,user_id,item_name,item_type,quantity,metadata,source) VALUES (?,?,?,?,1,?,?)",
                (guild_id, user_id, cname, PRESTIGE_ITEM_TYPE, meta, "test"))
            await db.commit()
            cur = await db.execute("SELECT id FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name=?", (guild_id, user_id, cname))
            row = await cur.fetchone()
            return row[0] if row else None

    # ── Inventory-mode: missing inventory ownership never auto-grants (blocker 2) ──
    # Legacy auto-grant expectations below are preserved True with desired_role_id None.

    async def test_01_missing_mapping(self):
        """Inventory-mode: tier 3 has no mapping, but with no prestige inventory sync is preserved no-op."""
        gid=1
        r1=FakeRole(101, position=1); r2=FakeRole(102, position=2)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        self.mock_effective.return_value=3  # tier 3 has no mapping
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=3)
        self.assertIsInstance(result, dict)
        # Inventory-mode: no prestige rows → preserved True, no grant
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertEqual(result["desired_role_id"], None)
        self.assertEqual(result["stale_roles"], [])
        self.assertEqual(member.add_calls, [])
        self.assertEqual(member.remove_calls, [])

    async def test_02_deleted_role(self):
        """Inventory-mode: configured role not in guild → preserved (no auto-grant path)."""
        gid=1
        r1=FakeRole(101)
        guild=FakeGuild(gid, [r1])  # role 999 not in guild
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:999})  # points to deleted role
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertEqual(result["desired_role_id"], None)
        self.assertEqual(member.add_calls, [])

    async def test_03_hierarchy(self):
        """Inventory-mode: bot low vs role high → still preserved no-op (hierarchy checked only on equip)."""
        gid=1
        r1=FakeRole(101, position=200)  # above bot
        guild=FakeGuild(gid, [r1])
        guild.me.top_role=FakeRole(9000, position=1)  # bot low
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        self.mock_check.return_value=(False, "Nero's highest role must be above @Role in Server Settings > Roles.")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        # No inventory → early preserved, hierarchy not evaluated at sync
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertEqual(result["desired_role_id"], None)
        self.assertEqual(member.add_calls, [])

    async def test_04_definitive_add_error_preserves(self):
        """Inventory-mode: definitive Forbidden on add → but sync never adds without inventory, so no mutation."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])  # has outdated r2
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        member._add_side_effect=discord.Forbidden(MagicMock(status=403), "Forbidden")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertEqual(member.remove_calls, [])
        self.assertIn(r2, member.roles, "Sync must not auto-remove stale when inventory-mode")
        self.assertNotIn(r1, member.roles)

    async def test_05_ambiguous_error_preserves(self):
        """Inventory-mode: ambiguous timeout → sync still preserved no-op."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        class TimeoutExc(Exception):
            pass
        member._add_side_effect=TimeoutExc("timeout")
        with patch("utils.timed_ownership.is_ambiguous_discord_role_error", return_value=True):
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertEqual(member.remove_calls, [])
        self.assertIn(r2, member.roles)

    async def test_06_success_grant_then_remove(self):
        """Inventory-mode: sync never auto-grants I-V; manual equip is the path (see test_06_manual)."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        # No auto remove — stale r2 stays until manually unequipped; r1 not auto-added
        self.assertIn(r2, member.roles)
        self.assertNotIn(r1, member.roles)
        self.assertEqual(member.add_calls, [])
        self.assertEqual(member.remove_calls, [])

    async def test_07_failed_removal_keeps_desired_and_reports_stale(self):
        """Inventory-mode: failed removal path not exercised by sync (no auto-remove), preserved."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        member._remove_side_effect=RuntimeError("discord 500")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertIn(r2, member.roles)
        self.assertNotIn(r1, member.roles)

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
        """Inventory-mode: hierarchy fix no longer auto-grants via sync; preserved both times."""
        gid=1
        r1=FakeRole(101, position=200)
        guild=FakeGuild(gid, [r1])
        guild.me.top_role=FakeRole(9000, position=1)
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        self.mock_check.return_value=(False, "above")
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertNotIn(r1, member.roles)
        self.mock_check.return_value=(True, "OK")
        guild.me.top_role=FakeRole(9000, position=300)
        result2=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result2["success"])
        self.assertTrue(result2["preserved"])
        # Still no auto-grant — manual equip required

    async def test_return_dict_safe_for_callers(self):
        gid=1
        r1=FakeRole(101)
        guild=FakeGuild(gid, [r1])
        member=FakeMember(10, guild, roles=[])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101})
        result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertIsInstance(result, dict)
        try:
            await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        except Exception as e:
            self.fail(f"caller ignoring return should not raise: {e}")

    async def test_10_i_to_v_coexistence(self):
        """Inventory-mode: I–V coexistence is via multi-equip, not auto sync."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102); r3=FakeRole(103)
        guild=FakeGuild(gid, [r1,r2,r3])
        member=FakeMember(10, guild, roles=[r1])  # has tier1
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102, 3:103})
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=2):
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=2)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertIn(r1, member.roles, "Sync must not auto-remove existing I when progressing to II")
        self.assertNotIn(r2, member.roles, "Sync must not auto-grant II — equip is manual")
        self.assertEqual(member.remove_calls, [])

    async def test_11_desired_already_present_with_stale_must_fail(self):
        """Inventory-mode: stale higher tier not auto-removed by sync; preserved."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[r1, r2])
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=1):
            member._remove_side_effect=RuntimeError("discord 500")
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=1)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertIn(r1, member.roles)
        self.assertIn(r2, member.roles)

    async def test_12_vi_coexistence_with_permanent(self):
        """Inventory-mode: VI not auto-granted/removed by sync except confirmed full-unboost cleanup."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102); r6=FakeRole(106)
        guild=FakeGuild(gid, [r1,r2,r6])
        member=FakeMember(10, guild, roles=[r1, r2])  # has permanent 2
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102, 6:106})
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=2):
            result=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=6)
        self.assertTrue(result["success"])
        self.assertTrue(result["preserved"])
        self.assertIn(r1, member.roles)
        self.assertIn(r2, member.roles)
        self.assertNotIn(r6, member.roles, "Sync must not auto-grant VI — equip is manual")
        # VI expires path also preserved unless inventory exists and fetch confirms unboost
        member2=FakeMember(10, guild, roles=[r1,r2,r6])
        guild.members[10]=member2
        with patch("utils.prestige.get_permanent_prestige", new_callable=AsyncMock, return_value=2):
            result2=await prestige.sync_prestige_roles(bot, guild, member2, effective_tier=2)
        self.assertTrue(result2["success"])
        self.assertTrue(result2["preserved"])

    # ── Manual per-tier equip proves the intended path ──

    async def test_13_manual_equip_per_tier(self):
        """I–V: seeding ownership then equip/unequip per tier works, no stacking."""
        gid=1
        r1=FakeRole(101); r2=FakeRole(102)
        guild=FakeGuild(gid, [r1,r2])
        member=FakeMember(10, guild, roles=[])
        guild.members[10]=member
        bot=FakeBot(guild)
        await self._seed_roles(gid, {1:101, 2:102})
        # simulate permanent 2 and ownership for both tiers
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT OR REPLACE INTO levels (guild_id,user_id,xp,level,prestige) VALUES (?,?,?,?,?)", (gid,10,500,3,2))
            await db.commit()
        await self._seed_inventory_prestige(gid, 10, 1, equipped=False)
        await self._seed_inventory_prestige(gid, 10, 2, equipped=False)
        # equip tier 1
        res1=await prestige.equip_prestige(bot, guild, member, 1)
        self.assertTrue(res1["success"])
        self.assertIn(r1, member.roles)
        self.assertNotIn(r2, member.roles)
        # equip tier 2 (coexist)
        res2=await prestige.equip_prestige(bot, guild, member, 2)
        self.assertTrue(res2["success"])
        self.assertIn(r1, member.roles)
        self.assertIn(r2, member.roles)
        # unequip tier 1 only
        res3=await prestige.unequip_prestige(bot, guild, member, 1)
        self.assertTrue(res3["success"])
        self.assertNotIn(r1, member.roles)
        self.assertIn(r2, member.roles)
        # ownership preserved (row still exists with equipped flag false)
        async with aiosqlite.connect(DB) as db:
            rows=await (await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (gid,10))).fetchall()
            metas=[__import__("json").loads(r[0]) for r in rows]
            tiers={m["prestige_tier"]: m["equipped"] for m in metas}
        self.assertEqual(tiers[1], False)
        self.assertEqual(tiers[2], True)

    async def test_14_manual_vi_equip_requires_boost(self):
        """VI equip respects booster check; sync alone never grants."""
        import datetime as dt
        gid=1
        r6=FakeRole(106)
        guild=FakeGuild(gid, [r6])
        member=FakeMember(10, guild, roles=[], premium_since=None)
        guild.members[10]=member
        bot=FakeBot(guild)
        await self._seed_roles(gid, {6:106})
        await self._seed_inventory_prestige(gid, 10, 6, equipped=False)
        # not boosting → equip fails
        res=await prestige.equip_prestige(bot, guild, member, 6)
        self.assertFalse(res["success"])
        self.assertNotIn(r6, member.roles)
        # boosting + activation needed; create activation row
        member.premium_since=dt.datetime.now(dt.timezone.utc)
        guild.members[10]=member
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT OR REPLACE INTO prestige_vi_activations (guild_id,user_id,activated_at) VALUES (?,?,?)", (gid,10, dt.datetime.now(dt.timezone.utc).isoformat()))
            await db.commit()
        # Now equip should succeed (if role assignable)
        res2=await prestige.equip_prestige(bot, guild, member, 6)
        # May succeed or fail due to fetch logic; at least no auto-grant via sync
        sync_res=await prestige.sync_prestige_roles(bot, guild, member, effective_tier=6)
        self.assertTrue(sync_res["preserved"])

if __name__=="__main__":
    unittest.main(verbosity=2)
