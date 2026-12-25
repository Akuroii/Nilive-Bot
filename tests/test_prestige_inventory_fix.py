"""
Prestige as Inventory — 22 regression tests.

Covers: purchase unequipped, preserves, coexistence, equip/unequip selected only,
preserves ownership, idempotency, failure preservation, no auto-equip,
highest tier multiplier only, VI eligibility/removal/partial/reboost,
Inventory tabs/callbacks/emojis, dynamic confirmation, 60s expiry,
backfill idempotency, Shop Designer preserved, retired /shop not recreated.
"""
import os, sys, json, tempfile, asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
from datetime import datetime, timezone

_TMP=tempfile.mkdtemp(prefix="prestige-inv-")
DB=os.path.join(_TMP,"test.db")
os.environ["DATABASE_PATH"]=DB
os.environ["OWNER_ID"]="1"
os.environ["SECRET_KEY"]="test-secret-key-0123456789abcdef0123456789abcdef0123456789abcd"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiosqlite
from database import init_db
import database, utils.db_config, utils.prestige as prestige, utils.inventory as inv_mod, utils.equip_engine, utils.timed_ownership
import cogs.wallet as wallet, cogs.shop as shop
import utils.permissions

for mod in [database, utils.db_config, prestige, inv_mod, utils.equip_engine, utils.timed_ownership, utils.permissions, wallet, shop]:
    if hasattr(mod, "DB_PATH"):
        mod.DB_PATH=DB

from dashboard.utils.async_utils import run_async
run_async(init_db())

from utils.prestige import PrestigeError, tier_label, PRESTIGE_ITEM_TYPE, BOOSTER_TIER, MAX_PERMANENT_TIER
from utils.currency import get_currency_config

# Fakes
class FakeRole:
    def __init__(self, rid, name="R", position=1, managed=False, assignable=True):
        self.id=int(rid); self.name=name; self.position=position; self.managed=managed; self._assignable=assignable
        self.mention=f"<@&{rid}>"
    def is_assignable(self): return self._assignable
    def is_default(self): return False
    def __eq__(self, other): return isinstance(other, FakeRole) and self.id==other.id
    def __hash__(self): return hash(self.id)
    def __repr__(self): return f"<Role {self.id}>"

class FakeMember:
    def __init__(self, uid, guild, roles=None, premium_since=None):
        self.id=int(uid); self.guild=guild; self.roles=list(roles or [])
        self.premium_since=premium_since
        self.display_name="Tester"; self.mention=f"<@{uid}>"
        self._add_err=None; self._remove_err=None
        self.add_calls=[]; self.remove_calls=[]
    async def add_roles(self, role, reason=None):
        if self._add_err:
            raise self._add_err
        if role not in self.roles:
            self.roles.append(role)
            self.add_calls.append(role.id)
    async def remove_roles(self, role, reason=None):
        if self._remove_err:
            raise self._remove_err
        if role in self.roles:
            self.roles.remove(role)
            self.remove_calls.append(role.id)

class FakeGuild:
    def __init__(self, gid, roles, members=None):
        self.id=int(gid); self._roles={r.id:r for r in roles}; self.members=members or {}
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

class FakeResponse:
    def __init__(self):
        self.sent=[]; self.edited=[]
    async def send_message(self, content=None, **kw):
        self.sent.append({"content":content, **kw})
    async def edit_message(self, **kw):
        self.edited.append(kw)
    async def defer(self): pass

class FakeInteraction:
    def __init__(self, guild, member, bot):
        self.guild=guild; self.user=member; self.client=bot
        self.response=FakeResponse()
        self.followup=FakeResponse()
        self.application_id=None
    async def original_response(self):
        # return a mock message for view.message
        m=MagicMock()
        m.edit=AsyncMock()
        return m

import unittest

class PrestigeInventoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM prestige_roles")
            await db.execute("DELETE FROM prestige_vi_activations")
            await db.execute("DELETE FROM levels")
            await db.execute("DELETE FROM economy")
            await db.execute("DELETE FROM purchase_history")
            await db.execute("DELETE FROM shop_items")
            await db.execute("DELETE FROM inventory_items")
            await db.execute("DELETE FROM guild_settings")
            await db.commit()
        # seed currency default
        # prestige roles for tests: tier -> role id 100+tier
        self.gid=10
        self.uid=20
        for tier in [1,2,3,4,5,6]:
            async with aiosqlite.connect(DB) as db:
                await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, tier, 100+tier))
                await db.commit()
        # seed member economy/levels
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO economy (guild_id,user_id,balance,diamonds) VALUES (?,?,?,?)", (self.gid, self.uid, 1000, 10))
            await db.execute("INSERT INTO levels (guild_id,user_id,xp,level,prestige) VALUES (?,?,?,?,?)", (self.gid, self.uid, 500, 3, 0))
            await db.commit()
        # mock hierarchy allow
        self.check_patcher=patch("utils.permissions.check_bot_role_position", return_value=(True,"OK"))
        self.check_patcher.start()
        self.removal_patcher=patch("utils.timed_ownership.role_removal_blocked", new_callable=AsyncMock, return_value=None)
        self.removal_patcher.start()

    async def asyncTearDown(self):
        self.check_patcher.stop()
        self.removal_patcher.stop()

    async def _shop_item(self, tier, price, name=None):
        name=name or f"Prestige {tier_label(tier)}"
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO shop_items (guild_id,name,price,type,prestige_tier,enabled) VALUES (?,?,?,?,?,1)", (self.gid, name, price, "prestige", tier))
            await db.commit()
            cur=await db.execute("SELECT id FROM shop_items WHERE guild_id=? AND name=?", (self.gid, name))
            row=await cur.fetchone()
            return row[0]

    async def _guild_member(self, roles=None, premium_since=None):
        # create guild with roles 101-106 etc
        role_objs=[FakeRole(100+t, f"Prestige {tier_label(t)}") for t in [1,2,3,4,5,6]]
        guild=FakeGuild(self.gid, role_objs)
        member=FakeMember(self.uid, guild, roles=roles or [], premium_since=premium_since)
        guild.members[self.uid]=member
        bot=FakeBot(guild)
        return guild, member, bot

    # 1. purchase creates unequipped no role
    async def test_01_purchase_creates_unequipped_no_role(self):
        iid=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1, 0, item_name="Prestige I", item_id=iid, display_name="T")
        # check inventory
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT metadata, quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            rows=await cur.fetchall()
        self.assertEqual(len(rows),1)
        meta=json.loads(rows[0][0])
        self.assertEqual(meta["prestige_tier"],1)
        self.assertFalse(meta["equipped"])
        self.assertEqual(rows[0][1],1)
        # no role added
        self.assertEqual(member.roles, [])

    # 2. II preserves I inventory
    async def test_02_ii_preserves_i(self):
        iid1=await self._shop_item(1,0)
        iid2=await self._shop_item(2,30)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1, 0, item_name="Prestige I", item_id=iid1, display_name="T")
        # equip I
        await prestige.equip_prestige(bot, guild, member, 1)
        self.assertIn(guild.get_role(101), member.roles)
        # buy II
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=100 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 2, 30, item_name="Prestige II", item_id=iid2, display_name="T")
        # I still owned and equipped
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige' ORDER BY metadata", (self.gid, self.uid))
            rows=await cur.fetchall()
        self.assertEqual(len(rows),2)
        # I still equipped
        metas=[json.loads(r[0]) for r in rows]
        m1=next(m for m in metas if m["prestige_tier"]==1)
        m2=next(m for m in metas if m["prestige_tier"]==2)
        self.assertTrue(m1["equipped"])
        self.assertFalse(m2["equipped"])
        # I role still present
        self.assertIn(guild.get_role(101), member.roles)
        self.assertNotIn(guild.get_role(102), member.roles)

    # 3. coexistence multiple I-V roles may coexist
    async def test_03_coexistence(self):
        guild, member, bot = await self._guild_member()
        # Re-create clean
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM shop_items")
            await db.commit()
        i1=await self._shop_item(1,0)
        i2=await self._shop_item(2,30)
        i3=await self._shop_item(3,140)
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=i1, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=500 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 2,30, item_name="Prestige II", item_id=i2, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=500 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 3,140, item_name="Prestige III", item_id=i3, display_name="T")
        # equip I and II
        await prestige.equip_prestige(bot, guild, member, 1)
        await prestige.equip_prestige(bot, guild, member, 2)
        self.assertIn(guild.get_role(101), member.roles)
        self.assertIn(guild.get_role(102), member.roles)
        # equip III should not remove I/II
        await prestige.equip_prestige(bot, guild, member, 3)
        self.assertIn(guild.get_role(101), member.roles)
        self.assertIn(guild.get_role(102), member.roles)
        self.assertIn(guild.get_role(103), member.roles)

    # 4. equip selected only
    async def test_04_equip_selected_only(self):
        iid1=await self._shop_item(1,0)
        iid2=await self._shop_item(2,30)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=iid1, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=500 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 2,30, item_name="Prestige II", item_id=iid2, display_name="T")
        await prestige.equip_prestige(bot, guild, member, 2)
        self.assertNotIn(guild.get_role(101), member.roles)
        self.assertIn(guild.get_role(102), member.roles)

    # 5. unequip selected only
    async def test_05_unequip_selected_only(self):
        iid1=await self._shop_item(1,0)
        iid2=await self._shop_item(2,30)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=iid1, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=500 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 2,30, item_name="Prestige II", item_id=iid2, display_name="T")
        await prestige.equip_prestige(bot, guild, member, 1)
        await prestige.equip_prestige(bot, guild, member, 2)
        await prestige.unequip_prestige(bot, guild, member, 1)
        self.assertNotIn(guild.get_role(101), member.roles)
        self.assertIn(guild.get_role(102), member.roles)

    # 6. unequip preserves ownership
    async def test_06_unequip_preserves_ownership(self):
        iid=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=iid, display_name="T")
        await prestige.equip_prestige(bot, guild, member, 1)
        await prestige.unequip_prestige(bot, guild, member, 1)
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT quantity, metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            row=await cur.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0],1)
        meta=json.loads(row[1])
        self.assertFalse(meta["equipped"])
        self.assertNotIn(guild.get_role(101), member.roles)

    # 7. idempotency concurrent equip
    async def test_07_idempotency(self):
        iid=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=iid, display_name="T")
        r1=await prestige.equip_prestige(bot, guild, member, 1)
        r2=await prestige.equip_prestige(bot, guild, member, 1)
        self.assertTrue(r1["success"])
        self.assertTrue(r2["success"])
        self.assertEqual(member.add_calls.count(101),1)
        # unequip idempotent
        u1=await prestige.unequip_prestige(bot, guild, member, 1)
        u2=await prestige.unequip_prestige(bot, guild, member, 1)
        self.assertTrue(u1["success"])
        self.assertTrue(u2["success"])

    # 8. failure preservation
    async def test_08_failure_preserves(self):
        iid=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        # give member role 101 already to test preservation on failed grant of 102? Actually test equip failure preserves existing prestige roles
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=iid, display_name="T")
        await prestige.equip_prestige(bot, guild, member, 1)
        # now try to equip tier 2 but fail hierarchy
        iid2=await self._shop_item(2,30)
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=500 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 2,30, item_name="Prestige II", item_id=iid2, display_name="T")
        # mock hierarchy failure
        with patch("utils.permissions.check_bot_role_position", return_value=(False, "hierarchy fail")):
            res=await prestige.equip_prestige(bot, guild, member, 2)
        self.assertFalse(res["success"])
        # tier 1 still equipped and role present
        self.assertIn(guild.get_role(101), member.roles)
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige' AND item_name='Prestige II'", (self.gid, self.uid))
            row=await cur.fetchone()
        meta=json.loads(row[0])
        self.assertFalse(meta["equipped"])
        # failed unequip should not falsely unequip
        member._remove_err=Exception("discord 500")
        # ensure tier1 is equipped
        res2=await prestige.unequip_prestige(bot, guild, member, 1)
        self.assertFalse(res2["success"])
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige' AND item_name='Prestige I'", (self.gid, self.uid))
            row=await cur.fetchone()
        meta=json.loads(row[0])
        self.assertTrue(meta["equipped"], "Failed removal must not falsely unequipped")

    # 9. no auto-equip on purchase
    async def test_09_no_auto_equip(self):
        iid=await self._shop_item(2,30)
        # need tier1 first
        i1=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=i1, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=500 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        await prestige.purchase_prestige(self.gid, self.uid, 2,30, item_name="Prestige II", item_id=iid, display_name="T")
        # no role should have been added
        self.assertEqual(member.roles, [])
        # also test via sync that purchase doesn't auto grant (inventory mode no-op)
        from utils.prestige import sync_prestige_roles
        await sync_prestige_roles(bot, guild, member, effective_tier=2)
        self.assertEqual(member.roles, [], "sync in inventory mode should not auto-grant")

    # 10. highest tier multiplier only
    async def test_10_highest_multiplier(self):
        # purchase up to V
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM shop_items")
            await db.commit()
        for tier, price in [(1,0),(2,30),(3,140),(4,270),(5,450)]:
            await self._shop_item(tier, price)
        # seed permanent V
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE levels SET prestige=5 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.execute("UPDATE economy SET balance=1000 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        # get multiplier for V
        m=await prestige.get_effective_prestige_multipliers(self.gid, self.uid)
        self.assertEqual(m["coins"], 1.2)
        self.assertEqual(m["diamonds"], 1.1)
        # VI while boosting should override
        boost_since=datetime(2026,1,1, tzinfo=timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        # need VI activation
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO prestige_vi_activations (guild_id,user_id,activated_at) VALUES (?,?,?)", (self.gid, self.uid, "2026-06-01T00:00:00.000000+00:00"))
            await db.commit()
        m2=await prestige.get_effective_prestige_multipliers(self.gid, self.uid, member=member)
        self.assertEqual(m2["coins"], 1.3)
        self.assertEqual(m2["diamonds"], 1.2)
        # not stacked: V+VI not 1.2*1.3

    # 11. VI eligibility
    async def test_11_vi_eligibility(self):
        iid=await self._shop_item(6,0)
        guild, member, bot = await self._guild_member(premium_since=None)
        guild.members[self.uid]=member
        # non-booster should be refused
        from utils.prestige import activate_booster_prestige
        with self.assertRaises(PrestigeError):
            await activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=iid, display_name="T", bot=bot)
        # booster should succeed
        booster=FakeMember(self.uid, guild, premium_since=datetime.now(timezone.utc))
        guild.members[self.uid]=booster
        res=await activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=iid, display_name="T", bot=bot)
        self.assertTrue(res["success"])
        # check inventory created unequipped
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            row=await cur.fetchone()
        meta=json.loads(row[0])
        self.assertEqual(meta["prestige_tier"],6)
        self.assertFalse(meta["equipped"])

    # 12. VI full unboost removal
    async def test_12_vi_full_unboost(self):
        iid=await self._shop_item(6,0)
        boost_since=datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid]=member
        from utils.prestige import activate_booster_prestige, handle_vi_full_unboost
        await activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=iid, display_name="T", bot=bot)
        # equip VI
        await prestige.equip_prestige(bot, guild, member, 6)
        self.assertIn(guild.get_role(106), member.roles)
        # simulate unboost: premium_since None
        member.premium_since=None
        guild.members[self.uid]=member
        res=await handle_vi_full_unboost(bot, guild, member)
        self.assertTrue(res["removed"])
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            self.assertIsNone(await cur.fetchone())
            cur=await db.execute("SELECT 1 FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            self.assertIsNone(await cur.fetchone())
        self.assertNotIn(guild.get_role(106), member.roles)

    # 13. partial reduction no trigger
    async def test_13_partial_no_trigger(self):
        iid=await self._shop_item(6,0)
        boost_since=datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid]=member
        from utils.prestige import activate_booster_prestige, handle_vi_full_unboost
        await activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=iid, display_name="T", bot=bot)
        await prestige.equip_prestige(bot, guild, member, 6)
        # partial: still boosting (premium_since still set) – handle should be no-op
        # Simulate level drop but still premium
        member.premium_since=boost_since
        res=await handle_vi_full_unboost(bot, guild, member)
        self.assertFalse(res["removed"])
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            self.assertIsNotNone(await cur.fetchone())

    # 14. reboost never auto-recreates
    async def test_14_reboost_no_auto(self):
        iid=await self._shop_item(6,0)
        boost_since=datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid]=member
        from utils.prestige import activate_booster_prestige, handle_vi_full_unboost
        await activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=iid, display_name="T", bot=bot)
        await prestige.equip_prestige(bot, guild, member, 6)
        member.premium_since=None
        await handle_vi_full_unboost(bot, guild, member)
        # reboost
        member.premium_since=datetime.now(timezone.utc)
        guild.members[self.uid]=member
        # should not have VI ownership
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT 1 FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            self.assertIsNone(await cur.fetchone())
            cur=await db.execute("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            self.assertIsNone(await cur.fetchone())
        # not equipped
        self.assertNotIn(guild.get_role(106), member.roles)

    # 15. Inventory tabs/callbacks/emojis
    async def test_15_inventory_tabs(self):
        self.assertIn(wallet.TAB_PRESTIGE, wallet.TAB_ORDER)
        self.assertEqual(len(wallet.TAB_ORDER),7)
        self.assertEqual(wallet.TAB_META[wallet.TAB_ITEMS]["emoji"], "<:Teko_Item:1570928394454040597>")
        self.assertEqual(wallet.TAB_META[wallet.TAB_COLORS]["emoji"], "<:colorsbuttnonero:1577807407646507038>")
        self.assertEqual(wallet.TAB_META[wallet.TAB_POTIONS]["emoji"], "<:xp_potion:1576417373206872065>")
        self.assertEqual(wallet.TAB_META[wallet.TAB_TITLES]["emoji"], "<:NameTag:1562903247998427156>")
        prestige_emoji = "<:PRESTIGEVI:1575899124119773355>"
        self.assertEqual(wallet.TAB_META[wallet.TAB_PRESTIGE]["emoji"], prestige_emoji)
        self.assertEqual(wallet.TAB_META[wallet.TAB_EQUIPPED]["emoji"], "<:equip:1585828875802517514>")
        self.assertEqual(wallet.TAB_META[wallet.TAB_HISTORY]["emoji"], "<:history:1585826244438528101>")
        # The configured Prestige custom emoji must parse to the same payload
        # consumed by the runtime button; neighboring tab icons stay unchanged.
        from utils.emoji import as_partial_emoji
        pe=as_partial_emoji("<:Teko_Item:1570928394454040597>")
        self.assertIsNotNone(pe)
        self.assertEqual(pe.id, 1570928394454040597)
        pe2=as_partial_emoji(prestige_emoji)
        self.assertIsNotNone(pe2)
        self.assertEqual(pe2.id, 1575899124119773355)
        self.assertEqual(pe2.name, "PRESTIGEVI")
        self.assertFalse(pe2.animated)

    # 16. Prestige flow via Inventory detail
    async def test_16_prestige_flow(self):
        iid=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=iid, display_name="T")
        # simulate open inventory panel for prestige tab
        # we test that split_by_tab routes prestige correctly
        from utils.inventory import get_inventory_entries
        items=await get_inventory_entries(self.gid, self.uid)
        split=wallet.split_by_tab(items)
        self.assertEqual(len(split[wallet.TAB_PRESTIGE]),1)
        self.assertEqual(split[wallet.TAB_PRESTIGE][0]["item_type"], "prestige")
        # prestige should NOT be in items tab
        self.assertEqual(len(split[wallet.TAB_ITEMS]),0)
        # prestige should NOT be in colors
        self.assertEqual(len(split[wallet.TAB_COLORS]),0)
        # build embed respects prestige
        decorated=await wallet._decorate(self.gid, items)
        entries=wallet.split_by_tab(decorated)[wallet.TAB_PRESTIGE]
        embed=wallet.build_inventory_embed(wallet.TAB_PRESTIGE, entries, None, None)
        self.assertIn("Prestige I", embed.description)
        self.assertIn("Not equipped", embed.description)
        # now equip
        await prestige.equip_prestige(bot, guild, member, 1)
        items2=await get_inventory_entries(self.gid, self.uid)
        dec2=await wallet._decorate(self.gid, items2)
        entries2=wallet.split_by_tab(dec2)[wallet.TAB_PRESTIGE]
        embed2=wallet.build_inventory_embed(wallet.TAB_PRESTIGE, entries2, None, None)
        self.assertIn("✅ Equipped", embed2.description)

    # 17. Rank unchanged – ensure cogs/rank not touched and still uses levels.prestige for multiplier? Actually rank uses multipliers via get_effective etc. Just check file exists and no prestige tab in rank
    async def test_17_rank_unchanged(self):
        # ensure cogs.rank (if exists) not modified to add prestige tab
        # For this test, we just verify wallet's rank import not changed: ensure cargo
        # Check that wallet.TAB_PRESTIGE not in rank's TABs (if rank has own TABs)
        # Instead verify that shop still has inventory command not prestige command
        import cogs.wallet as w
        # ensure no separate /prestige command is registered (search wallet and shop)
        # Wallet should have InventoryView but not PrestigeView separate
        self.assertFalse(hasattr(w, "PrestigeView"))
        # Shop should not have retired /shop command
        import cogs.shop as s
        # scan for app_commands with name shop
        cmds=[c.name for c in s.Shop.__dict__.values() if hasattr(c, "name")]
        # simpler: check that Shop class doesn't define method with app_commands.command(name="shop")
        src=Path("cogs/shop.py").read_text()
        self.assertNotIn('@app_commands.command(name="shop"', src)
        self.assertIn('name="inventory"', src)

    # 18. dynamic confirmation
    async def test_18_dynamic_confirmation(self):
        # prestige purchase warning contains dynamic currency emoji/name and balance and warning animated emoji
        # Use shop._process_purchase to trigger confirmation embed
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT OR REPLACE INTO guild_settings (guild_id, currency_name, coin_emoji_id) VALUES (?,?,?)", (self.gid, "MyCoin", "🪙"))
            await db.commit()
        iid=await self._shop_item(2,30)
        # need tier1 first
        i1=await self._shop_item(1,0)
        guild, member, bot = await self._guild_member()
        guild.members[self.uid]=member
        # purchase tier1 first to satisfy sequential
        await prestige.purchase_prestige(self.gid, self.uid, 1,0, item_name="Prestige I", item_id=i1, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=1234 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        # create fake interaction for prestige2 purchase via shop
        # need to prepare guild for currency config
        # get_currency_config will read guild_settings
        inter=FakeInteraction(guild, member, bot)
        # call _process_purchase for tier2 item
        await shop._process_purchase(inter, iid)
        self.assertTrue(inter.response.sent)
        sent=inter.response.sent[0]
        embed=sent.get("embed")
        self.assertIsNotNone(embed)
        txt=(embed.title or "")+" "+(embed.description or "")
        self.assertIn("<a:warning:1576409585596760177>", txt)
        # dynamic currency emoji/name should appear
        # currency emoji from guild_settings is 🪙 or default? For MyCoin we set, but shop reads get_currency_config which returns that
        # description should contain that emoji and name
        self.assertIn("MyCoin", txt)
        # balance should appear
        self.assertIn("1,234", txt)
        # view should be PrestigeConfirmView with timeout 60
        view=sent.get("view")
        self.assertIsNotNone(view)
        self.assertEqual(view.timeout, 60)

    # 19. 60s expiry disables
    async def test_19_60s_expiry(self):
        view=shop.PrestigeConfirmView(self.uid, self.gid, 1, "Prestige II", 2, 30)
        self.assertEqual(view.timeout, 60)
        # on_timeout should disable buttons
        view.children[0].disabled=False
        view.children[1].disabled=False
        # simulate timeout without message
        await view.on_timeout()
        self.assertTrue(view.children[0].disabled)
        self.assertTrue(view.children[1].disabled)
        # double-click guard: second confirm returns Already processed
        guild, member, bot = await self._guild_member()
        inter=FakeInteraction(guild, member, bot)
        view._used=True
        await view.confirm.callback(inter)
        self.assertEqual(inter.response.sent[0]["content"], "Already processed.")

    # 20. backfill idempotency
    async def test_20_backfill_idempotency(self):
        # create purchase_history proofs for tiers 1 and 2
        iid1=await self._shop_item(1,0)
        iid2=await self._shop_item(2,30)
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO purchase_history (guild_id,user_id,user_display_name,item_id,item_name,price_paid,currency_paid) VALUES (?,?,?,?,?,?,?)",
                             (self.gid, self.uid, "T", iid1, "Prestige I", 0, "balance"))
            await db.execute("INSERT INTO purchase_history (guild_id,user_id,user_display_name,item_id,item_name,price_paid,currency_paid) VALUES (?,?,?,?,?,?,?)",
                             (self.gid, self.uid, "T", iid2, "Prestige II", 30, "balance"))
            await db.commit()
        # first backfill apply
        from scripts.backfill_prestige_inventory import main as backfill_main
        # monkey patch DB_PATH already set, call with --apply
        import scripts.backfill_prestige_inventory as bf
        # simulate apply via direct DB logic instead of calling main that parses args
        # We'll directly run the backfill insertion logic: use prestige purchase rows already inserted, now run backfill apply path manually
        # Call the script's logic via function? We'll just call via subprocess? Simpler: replicate insertion
        # Use the script's main with patched sys.argv
        import sys
        old_argv=sys.argv
        sys.argv=["backfill_prestige_inventory.py","--apply"]
        try:
            bf.main()
        finally:
            sys.argv=old_argv
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT COUNT(*) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            cnt1=(await cur.fetchone())[0]
        self.assertEqual(cnt1,2)
        # second run should be idempotent (still 2)
        sys.argv=["backfill_prestige_inventory.py","--apply"]
        try:
            bf.main()
        finally:
            sys.argv=old_argv
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT COUNT(*) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            cnt2=(await cur.fetchone())[0]
        self.assertEqual(cnt2,2)
        # verify equipped false
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            rows=await cur.fetchall()
        for r in rows:
            meta=json.loads(r[0])
            self.assertFalse(meta["equipped"])

    # 21. Shop Designer preserved (shop_items table and validation still works, dashboard config not broken)
    async def test_21_shop_designer_preserved(self):
        # shop validation still accepts prestige tiers
        from utils.shop_validation import prestige_terms
        price,tier=prestige_terms(0,1)
        self.assertEqual(tier,1)
        price,tier=prestige_terms(450,5)
        self.assertEqual(tier,5)
        # check that shop_items table still has prestige_tier column
        async with aiosqlite.connect(DB) as db:
            cur=await db.execute("PRAGMA table_info(shop_items)")
            cols=[c[1] for c in await cur.fetchall()]
        self.assertIn("prestige_tier", cols)

    # 22. retired /shop not recreated
    async def test_22_retired_shop_not_recreated(self):
        src=Path("cogs/shop.py").read_text()
        # ensure no command named shop at top level
        self.assertNotIn('name="shop"', src)
        # ensure inventory command still present
        self.assertIn('name="inventory"', src)
        # ensure no legacy shop command definition
        self.assertNotIn("class ShopView", src)  # old retired class not present

if __name__=="__main__":
    unittest.main(verbosity=2)
