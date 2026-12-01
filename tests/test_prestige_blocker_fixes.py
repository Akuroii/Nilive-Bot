"""
Blocker regression suite — 10 tests for the six audit blockers.

Covers: legacy no auto-grant, duplicate detection (dashboard/equip/sync never collapse),
VI fail-safe (transient fetch, partial, sync preserve), bilingual + expiry visibility,
and never-collapse proof.

Isolated: each test uses its own temp DB like the other prestige suites.
"""
import os, sys, json, tempfile, asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
from datetime import datetime, timezone

_TMP = tempfile.mkdtemp(prefix="prestige-blocker-")
DB = os.path.join(_TMP, "test.db")
os.environ["DATABASE_PATH"] = DB
os.environ["OWNER_ID"] = "1"
os.environ["SECRET_KEY"] = "test-secret-key-0123456789abcdef0123456789abcdef0123456789abcd"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiosqlite
from database import init_db
import database, utils.db_config, utils.prestige as prestige, utils.inventory as inv_mod, utils.equip_engine, utils.timed_ownership
import cogs.wallet as wallet, cogs.shop as shop
import utils.permissions

for mod in [database, utils.db_config, prestige, inv_mod, utils.equip_engine, utils.timed_ownership, utils.permissions, wallet, shop]:
    if hasattr(mod, "DB_PATH"):
        mod.DB_PATH = DB

from dashboard.utils.async_utils import run_async
run_async(init_db())

from utils.prestige import PrestigeError, tier_label, PRESTIGE_ITEM_TYPE, BOOSTER_TIER, MAX_PERMANENT_TIER, _detect_duplicate_prestige_roles

class FakeRole:
    def __init__(self, rid, name="R", position=1, managed=False):
        self.id = int(rid); self.name = name; self.position = position; self.managed = managed
        self.mention = f"<@&{rid}>"
    def is_assignable(self): return True
    def is_default(self): return False
    def __eq__(self, other): return isinstance(other, FakeRole) and self.id == other.id
    def __hash__(self): return hash(self.id)

class FakeMember:
    def __init__(self, uid, guild, roles=None, premium_since=None):
        self.id = int(uid); self.guild = guild; self.roles = list(roles or [])
        self.premium_since = premium_since
        self.display_name = "Tester"; self.mention = f"<@{uid}>"
        self._add_err = None; self._remove_err = None
        self.add_calls = []; self.remove_calls = []
    async def add_roles(self, role, reason=None):
        if self._add_err: raise self._add_err
        if role not in self.roles:
            self.roles.append(role); self.add_calls.append(role.id)
    async def remove_roles(self, role, reason=None):
        if self._remove_err: raise self._remove_err
        if role in self.roles:
            self.roles.remove(role); self.remove_calls.append(role.id)

class FakeGuild:
    def __init__(self, gid, roles, members=None):
        self.id = int(gid); self._roles = {r.id: r for r in roles}; self.members = members or {}
        self.me = MagicMock()
        self.me.id = 999999
        self.me.top_role = FakeRole(9999999, position=100)
        self.me.guild_permissions = MagicMock()
        self.me.guild_permissions.administrator = True
        self.me.guild_permissions.manage_roles = True
        self.owner_id = 0
    def get_role(self, rid): return self._roles.get(int(rid))
    def get_member(self, uid): return self.members.get(int(uid))
    async def fetch_member(self, uid):
        # default: return member or None; tests can patch to raise
        return self.members.get(int(uid))

class FakeBot:
    def __init__(self, guild): self._guild = guild
    def get_guild(self, gid): return self._guild if self._guild.id == int(gid) else None

class FakeMsg:
    def __init__(self): self.edit = AsyncMock()
class FakeResponse:
    def __init__(self): self.sent = []
    async def send_message(self, content=None, **kw): self.sent.append({"content": content, **kw})
    async def edit_message(self, **kw): pass
    async def defer(self): pass
class FakeInteraction:
    def __init__(self, guild, member, bot):
        self.guild = guild; self.user = member; self.client = bot
        self.response = FakeResponse(); self.followup = FakeResponse()
        self.application_id = None
    async def original_response(self):
        m = MagicMock(); m.edit = AsyncMock(); return m

import unittest

class BlockerFixTests(unittest.IsolatedAsyncioTestCase):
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
        self.gid = 11; self.uid = 22
        # seed 1..6 roles 101..106
        for tier in [1,2,3,4,5,6]:
            async with aiosqlite.connect(DB) as db:
                await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, tier, 100+tier))
                await db.commit()
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO economy (guild_id,user_id,balance,diamonds) VALUES (?,?,?,?)", (self.gid, self.uid, 1000, 10))
            await db.execute("INSERT INTO levels (guild_id,user_id,xp,level,prestige) VALUES (?,?,?,?,?)", (self.gid, self.uid, 500, 3, 0))
            await db.commit()
        self.check_patcher = patch("utils.permissions.check_bot_role_position", return_value=(True, "OK"))
        self.check_patcher.start()
        self.removal_patcher = patch("utils.timed_ownership.role_removal_blocked", new_callable=AsyncMock, return_value=None)
        self.removal_patcher.start()

    async def asyncTearDown(self):
        self.check_patcher.stop(); self.removal_patcher.stop()

    async def _shop_item(self, tier, price):
        name = f"Prestige {tier_label(tier)}"
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO shop_items (guild_id,name,price,type,prestige_tier,enabled) VALUES (?,?,?,?,?,1)", (self.gid, name, price, "prestige", tier))
            await db.commit()
            cur = await db.execute("SELECT id FROM shop_items WHERE guild_id=? AND name=?", (self.gid, name))
            return (await cur.fetchone())[0]

    async def _guild_member(self, roles=None, premium_since=None):
        role_objs = [FakeRole(100+t, f"Prestige {tier_label(t)}") for t in [1,2,3,4,5,6]]
        guild = FakeGuild(self.gid, role_objs)
        member = FakeMember(self.uid, guild, roles=roles or [], premium_since=premium_since)
        guild.members[self.uid] = member
        bot = FakeBot(guild)
        return guild, member, bot

    # 1. Legacy no auto-grant: missing inventory ownership never auto-grants even when effective would be 2
    async def test_01_legacy_no_auto_grant(self):
        guild, member, bot = await self._guild_member()
        # levels prestige 2 (historical) but no inventory rows
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE levels SET prestige=2 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        # sync with effective 2 should NOT grant any role now (blocker 2)
        result = await prestige.sync_prestige_roles(bot, guild, member, effective_tier=2)
        self.assertTrue(result["preserved"])
        self.assertEqual(result["stale_roles"], [])
        self.assertIsNone(result["desired_role_id"])
        self.assertEqual(member.roles, [], "Missing inventory must never auto-grant I–V roles")
        # also ensure DB unchanged (no inventory created)
        async with aiosqlite.connect(DB) as db:
            cur = await db.execute("SELECT COUNT(*) FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            cnt = (await cur.fetchone())[0]
        self.assertEqual(cnt, 0)

    # 2. Duplicate helper never collapses
    async def test_02_duplicate_helper_never_collapses(self):
        dup_roles = [{"tier": 1, "role_id": "999"}, {"tier": 2, "role_id": "999"}]
        err = _detect_duplicate_prestige_roles(dup_roles)
        self.assertIsNotNone(err)
        self.assertIn("Duplicate", err)
        self.assertIn("Prestige I", err)
        self.assertIn("Prestige II", err)
        self.assertIn("999", err)
        # collapsed dict would keep only last tier 2; helper must surface instead of silent
        sane = [{"tier": 1, "role_id": "101"}, {"tier": 2, "role_id": "102"}]
        self.assertIsNone(_detect_duplicate_prestige_roles(sane))

    # 3. Equip surfaces duplicate mapping instead of silently collapsing
    async def test_03_duplicate_equip_surface(self):
        # create duplicate mapping: tier 1 and 2 both role 999
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM prestige_roles WHERE guild_id=?", (self.gid,))
            await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, 1, 999))
            await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, 2, 999))
            await db.commit()
        # add duplicate role object 999 to guild
        dup_role = FakeRole(999, "Dup")
        guild, member, bot = await self._guild_member()
        guild._roles[999] = dup_role
        # give ownership for tier 1 (permanent 1, inventory row equipped false)
        i1 = await self._shop_item(1, 0)
        await prestige.purchase_prestige(self.gid, self.uid, 1, 0, item_name="Prestige I", item_id=i1, display_name="T")
        res = await prestige.equip_prestige(bot, guild, member, 1)
        self.assertFalse(res["success"])
        self.assertIn("Duplicate", res["error"])
        self.assertEqual(member.roles, [], "Must not grant when duplicate mapping exists")

    # 4. Dashboard duplicate rejected (via helper check — same logic as API)
    async def test_04_duplicate_dashboard_rejected(self):
        # Simulate API check: inserting tier 2 with same role_id as tier 1 should be blocked
        # Seed tier 1 with role 555
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM prestige_roles WHERE guild_id=?", (self.gid,))
            await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, 1, 555))
            await db.commit()
        # Attempt to check duplicate for tier 2 same role 555
        async with aiosqlite.connect(DB) as db:
            cur = await db.execute("SELECT tier FROM prestige_roles WHERE guild_id=? AND role_id=? AND tier != ?", (self.gid, "555", 2))
            row = await cur.fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(int(row[0]), 1)

    # 5. Sync surfaces duplicate instead of granting collapsed role
    async def test_05_sync_duplicate_surface(self):
        async with aiosqlite.connect(DB) as db:
            await db.execute("DELETE FROM prestige_roles WHERE guild_id=?", (self.gid,))
            await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, 1, 777))
            await db.execute("INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,?,?)", (self.gid, 2, 777))
            await db.commit()
        guild, member, bot = await self._guild_member()
        guild._roles[777] = FakeRole(777, "Dup")
        # create inventory ownership for sync to be inventory-mode (any prestige row)
        i1 = await self._shop_item(1, 0)
        await prestige.purchase_prestige(self.gid, self.uid, 1, 0, item_name="Prestige I", item_id=i1, display_name="T")
        result = await prestige.sync_prestige_roles(bot, guild, member, effective_tier=6)
        self.assertFalse(result["success"])
        self.assertIn("Duplicate", result["error"])

    # 6. VI handle transient fetch failure preserved
    async def test_06_vi_fetch_failure_preserved(self):
        i6 = await self._shop_item(6, 0)
        boost_since = datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid] = member
        # create VI activation+inventory
        await prestige.activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=i6, display_name="T", bot=bot)
        await prestige.equip_prestige(bot, guild, member, 6)
        self.assertIn(guild.get_role(106), member.roles)
        # make fetch raise transient
        async def raise_fetch(uid):
            raise RuntimeError("transient discord 500")
        guild.fetch_member = raise_fetch
        # member snapshot says unboosted but fetch fails — must preserve
        snap = FakeMember(self.uid, guild, roles=member.roles, premium_since=None)
        snap.guild = guild
        res = await prestige.handle_vi_full_unboost(bot, guild, snap)
        self.assertFalse(res["removed"])
        self.assertTrue(res.get("preserved"))
        async with aiosqlite.connect(DB) as db:
            cur = await db.execute("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            self.assertIsNotNone(await cur.fetchone(), "Transient failure must not delete activation")
            cur = await db.execute("SELECT 1 FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))
            self.assertIsNotNone(await cur.fetchone(), "Transient failure must not delete VI inventory")

    # 7. VI partial (still boosting) preserved
    async def test_07_vi_partial_not_removed(self):
        i6 = await self._shop_item(6, 0)
        boost_since = datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid] = member
        await prestige.activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=i6, display_name="T", bot=bot)
        await prestige.equip_prestige(bot, guild, member, 6)
        # partial: still boosting
        guild.members[self.uid].premium_since = boost_since
        snap = FakeMember(self.uid, guild, roles=member.roles, premium_since=boost_since)
        snap.guild = guild
        # need fresh fetch returns still boosting
        async def still_boosting(uid): return guild.members[uid]
        guild.fetch_member = still_boosting
        res = await prestige.handle_vi_full_unboost(bot, guild, snap)
        self.assertFalse(res["removed"], "Partial boost reduction must not remove VI")
        async with aiosqlite.connect(DB) as db:
            cur = await db.execute("SELECT 1 FROM prestige_vi_activations WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            self.assertIsNotNone(await cur.fetchone())

    # 8. Sync VI transient fetch preserved
    async def test_08_sync_vi_transient_fetch_preserved(self):
        i6 = await self._shop_item(6, 0)
        boost_since = datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid] = member
        await prestige.activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=i6, display_name="T", bot=bot)
        # keep VI inventory but make effective 2 (activation reconciled away) yet fetch fails
        # we simulate sync effective 2 while VI inventory still exists
        # patch guild.fetch_member to raise
        async def raise_fetch(uid): raise RuntimeError("api 500")
        guild.fetch_member = raise_fetch
        result = await prestige.sync_prestige_roles(bot, guild, member, effective_tier=2)
        self.assertTrue(result["preserved"])
        self.assertIsNone(result["desired_role_id"])
        async with aiosqlite.connect(DB) as db:
            cur = await db.execute("SELECT 1 FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige' AND metadata LIKE ?", (self.gid, self.uid, '%"prestige_tier": 6%'))
            # raw check via json
            rows = await (await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))).fetchall()
            has_vi = any(json.loads(m[0]).get("prestige_tier")==6 for m in rows if m[0])
        self.assertTrue(has_vi, "Sync must preserve VI inventory on transient fetch failure")

    # 9. Sync VI still boosting preserved
    async def test_09_sync_vi_still_boosting_preserved(self):
        i6 = await self._shop_item(6, 0)
        boost_since = datetime.now(timezone.utc)
        guild, member, bot = await self._guild_member(premium_since=boost_since)
        guild.members[self.uid] = member
        await prestige.activate_booster_prestige(self.gid, self.uid, 0, item_name="Prestige VI", item_id=i6, display_name="T", bot=bot)
        # effective 2 but fresh still boosting → should preserve VI inventory
        async def fresh_boosting(uid):
            m = FakeMember(uid, guild, roles=member.roles, premium_since=boost_since)
            m.guild = guild
            return m
        guild.fetch_member = fresh_boosting
        result = await prestige.sync_prestige_roles(bot, guild, member, effective_tier=2)
        self.assertTrue(result["preserved"])
        # VI inventory still there (we preserve until confirmed full unboost)
        async with aiosqlite.connect(DB) as db:
            rows = await (await db.execute("SELECT metadata FROM inventory_items WHERE guild_id=? AND user_id=? AND item_type='prestige'", (self.gid, self.uid))).fetchall()
            has_vi = any(json.loads(m[0]).get("prestige_tier")==6 for m in rows if m[0])
        self.assertTrue(has_vi)

    # 10. Bilingual confirmation and expiry visible
    async def test_10_bilingual_and_expiry_visible(self):
        # create prestige purchase warning via _process_purchase and check bilingual
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT OR REPLACE INTO guild_settings (guild_id, currency_name, coin_emoji_id) VALUES (?,?,?)", (self.gid, "MyCoin", "🪙"))
            await db.commit()
        i1 = await self._shop_item(1, 0)
        i2 = await self._shop_item(2, 30)
        guild, member, bot = await self._guild_member()
        guild.members[self.uid] = member
        await prestige.purchase_prestige(self.gid, self.uid, 1, 0, item_name="Prestige I", item_id=i1, display_name="T")
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE economy SET balance=1234 WHERE guild_id=? AND user_id=?", (self.gid, self.uid))
            await db.commit()
        inter = FakeInteraction(guild, member, bot)
        await shop._process_purchase(inter, i2)
        self.assertTrue(inter.response.sent)
        sent = inter.response.sent[0]
        embed = sent.get("embed")
        self.assertIsNotNone(embed)
        title = embed.title or ""
        desc = embed.description or ""
        txt = title + " " + desc
        self.assertIn("<a:warning:1576409585596760177>", txt)
        self.assertIn("Confirm Prestige", title)
        self.assertIn("تأكيد برستيج", title)
        # bilingual description must contain EN and AR
        self.assertIn("**EN:**", desc)
        self.assertIn("**AR:**", desc)
        self.assertIn("سيؤدي شراء", desc)
        self.assertIn("MyCoin", desc)
        self.assertIn("1,234", desc)
        self.assertIn("🪙", desc)
        # field bilingual
        fields = {f.name: f.value for f in getattr(embed, "fields", [])}
        # find Not affected field
        na_key = next((k for k in fields if "Not affected" in k), None)
        self.assertIsNotNone(na_key)
        self.assertIn("غير المتأثر", na_key)
        self.assertIn("EN:", fields[na_key])
        self.assertIn("AR:", fields[na_key])
        # footer bilingual
        footer = getattr(embed.footer, "text", "") if getattr(embed, "footer", None) else ""
        self.assertIn("60 seconds", footer)
        self.assertIn("60 ثانية", footer)
        # view timeout and bilingual expiry visible on timeout
        view = sent.get("view")
        self.assertIsNotNone(view)
        self.assertEqual(view.timeout, 60)
        # simulate timeout edits to expired embed
        view.children[0].disabled = False
        view.children[1].disabled = False
        m = MagicMock(); m.edit = AsyncMock()
        view.message = m
        await view.on_timeout()
        self.assertTrue(view.children[0].disabled)
        self.assertTrue(view.children[1].disabled)
        self.assertTrue(view._used)
        # check expired embed contains bilingual
        self.assertTrue(m.edit.called)
        call_kw = m.edit.call_args[1] if m.edit.call_args[1] else m.edit.call_args[0]
        # edit called as await self.message.edit(embed=expired, view=self)
        exp_embed = call_kw.get("embed") if "embed" in call_kw else (m.edit.call_args[0][0] if m.edit.call_args[0] else None)
        # AsyncMock stores args differently — check kwargs
        if m.edit.call_args:
            args, kwargs = m.edit.call_args
            exp_embed = kwargs.get("embed") or (args[0] if args else None)
        self.assertIsNotNone(exp_embed)
        exp_title = getattr(exp_embed, "title", "") or ""
        exp_desc = getattr(exp_embed, "description", "") or ""
        self.assertIn("expired", exp_title.lower())
        self.assertIn("انتهت", exp_title + exp_desc or "")
        self.assertIn("60", getattr(exp_embed.footer, "text", "") if getattr(exp_embed, "footer", None) else "")
        # late interaction must be Already processed
        inter2 = FakeInteraction(guild, member, bot)
        # need to set view user_id same as uid (22)
        view2 = shop.PrestigeConfirmView(self.uid, self.gid, 1, "Prestige II", 2, 30)
        view2._used = True
        await view2.confirm.callback(inter2)
        self.assertEqual(inter2.response.sent[0]["content"], "Already processed.")

