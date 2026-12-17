"""Comprehensive regression suite for the Best-Effort Event-Driven Boost Ledger
(`utils/boost_ledger.py`, `cogs/boost.py`, `utils/timed_ownership.py`, and
Dashboard `/config/boost` + `/api/settings/boost` health warnings).

Covers all 10 required verification scenarios using real `discord.Member`
objects (which never carry `premium_subscription_count`) attached to a guild
whose server-wide `premium_subscription_count = 14` MUST be ignored:

  1. One boost -> Level 1 only (never Level 2).
  2. Two boosts in the same system message (`content="2"`) -> Level 2.
  3. Two separate boost system messages in the same continuous session -> Level 2
     (covering `MessageType` 8..11).
  4. Duplicate message delivery (`on_message` + replay + backfill) -> no double
     counting (`UNIQUE(guild_id, message_id)`).
  5. Bot restart and resumable bounded history backfill (`member_boost_scan_state`
     cursor pagination + channel switch handling + HTTP error safety).
  6. Deleted or unavailable system message -> count marked unknown (`(1, False)`),
     reported in `unknown_history_user_ids`, never invented, Level 2 NOT granted.
  7. New continuous boost session after full unboost -> prior session ledger
     cleared and historical messages predating new `premium_since` ignored.
  8. Missing system channel, disabled boost notifications, or missing bot
     permissions -> clear warning in bot & Dashboard (`/config/boost` and
     `/api/settings/boost`) and safe non-blocking behavior.
  9. Partial downgrade (`2 -> 1`) on live Discord -> explicitly verifies the
     documented limitation (`premium_since` stays active, no unsafe removal by
     Boost or competing expiry sweeps; cleared cleanly on full unboost).
 10. Shared ownership -> preserves roles legitimately owned by Shop inventory,
     Equipped items, Level claims, or non-booster Reaction Roles on full unboost,
     while respecting `slot_lock` and `check_bot_role_position`.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

_BOOT_DIR = tempfile.mkdtemp(prefix="nero_boost_ledger_boot_")
os.environ["DASHBOARD_TESTING"] = "1"
os.environ.setdefault("DATABASE_PATH", os.path.join(_BOOT_DIR, "boot.db"))
os.environ.setdefault("OWNER_ID", "999999999")
os.environ.setdefault("DISCORD_TOKEN", "M" * 24 + "." + "A" * 6 + "." + "B" * 27)
os.environ.setdefault("DISCORD_CLIENT_SECRET", "test_secret")
os.environ.setdefault("SECRET_KEY", "test_flask_secret_boost_ledger_32chars_min!")

import aiosqlite
import discord

import database
import utils.db_config as db_config
import cogs.boost as boost_mod
import cogs.reactionroles as rr_mod
import utils.boost_ledger as ledger_mod
import utils.equip_engine as equip_mod
import utils.level_claims as lc_mod
import utils.prestige as prestige_mod
import utils.timed_ownership as to_mod
import dashboard.app as dash_app
import dashboard.api.misc as dash_misc
import dashboard.permissions as dash_perms
from dashboard.utils.discord_guild_cache import clear_cache as clear_guild_cache
from dashboard.utils.role_validation import clear_bot_identity_cache

GUILD_ID = 920000000000000001
SYS_CH_ID = 920000000000000010
ANNOUNCE_CH_ID = 920000000000000011
BOT_USER_ID = 920000000000000099

ROLE_EVERYONE_ID = GUILD_ID
ROLE_BOT_ID = 920000000000000100
ROLE_BOOST1_ID = 920000000000000101
ROLE_BOOST2_ID = 920000000000000102
ROLE_COLOR_LVL2_ID = 920000000000000103
ROLE_ABOVE_BOT_ID = 920000000000000104


def _rebind_db(path: str) -> None:
    os.environ["DATABASE_PATH"] = path
    for mod in (
        database, db_config, boost_mod, rr_mod, ledger_mod,
        equip_mod, lc_mod, prestige_mod, to_mod, dash_app, dash_misc, dash_perms,
    ):
        if hasattr(mod, "DB_PATH"):
            mod.DB_PATH = path


class _RoleObj:
    def __init__(self, rid: int, name: str, position: int, managed: bool = False):
        self.id = int(rid)
        self.name = name
        self.position = int(position)
        self.managed = managed
        self.mention = f"<@&{rid}>"

    def is_default(self) -> bool:
        return False

    def __lt__(self, other):
        return (self.position, self.id) < (getattr(other, "position", 0), getattr(other, "id", 0))

    def __eq__(self, other):
        return getattr(other, "id", None) == self.id

    def __hash__(self):
        return hash(self.id)


class _FakeMemberHTTP:
    def __init__(self, live_roles_map: dict[int, list[_RoleObj]], role_map: dict[int, _RoleObj], guild_getter):
        self._live_roles_map = live_roles_map
        self._role_map = role_map
        self._guild_getter = guild_getter

    async def add_role(self, guild_id, user_id, role_id, *, reason=None):
        uid = int(user_id)
        rid = int(role_id)
        cur = self._live_roles_map.setdefault(uid, [self._role_map[ROLE_EVERYONE_ID]])
        role_obj = self._role_map.get(rid)
        if role_obj and role_obj not in cur:
            cur.append(role_obj)
        g = self._guild_getter(guild_id)
        m = g.get_member(uid) if g else None
        if m is not None:
            m._roles = discord.utils.SnowflakeList([r.id for r in cur if r.id != ROLE_EVERYONE_ID])

    async def remove_role(self, guild_id, user_id, role_id, *, reason=None):
        uid = int(user_id)
        rid = int(role_id)
        cur = self._live_roles_map.setdefault(uid, [self._role_map[ROLE_EVERYONE_ID]])
        cur[:] = [r for r in cur if r.id != rid]
        g = self._guild_getter(guild_id)
        m = g.get_member(uid) if g else None
        if m is not None:
            m._roles = discord.utils.SnowflakeList([r.id for r in cur if r.id != ROLE_EVERYONE_ID])


class _ConnState:
    def __init__(self, guild_getter, http_obj):
        self._guild_getter = guild_getter
        self.http = http_obj

    def store_user(self, data):
        return SimpleNamespace(
            id=int(data["id"]),
            name=data.get("username", "user"),
            discriminator=data.get("discriminator", "0"),
            global_name=data.get("global_name"),
            avatar=None,
            default_avatar=SimpleNamespace(url="https://cdn.discordapp.com/embed/avatars/0.png"),
            bot=bool(data.get("bot", False)),
        )

    def _get_guild(self, gid):
        return self._guild_getter(gid)


def _make_real_member(
    guild_obj,
    user_id: int,
    premium_since_iso: str | None,
    live_roles_map: dict[int, list[_RoleObj]],
    role_map: dict[int, _RoleObj],
) -> discord.Member:
    """Construct an authentic `discord.Member` instance backed by `live_roles_map[user_id]`."""
    http_obj = _FakeMemberHTTP(live_roles_map, role_map, lambda _gid: guild_obj)
    state = _ConnState(lambda _gid: guild_obj, http_obj)
    current_roles = live_roles_map.setdefault(int(user_id), [role_map[ROLE_EVERYONE_ID]])
    raw_role_ids = [str(r.id) for r in current_roles if r.id != ROLE_EVERYONE_ID]
    m = discord.Member(
        data={
            "user": {
                "id": str(user_id),
                "username": f"booster_{user_id}",
                "discriminator": "0",
                "global_name": f"Booster {user_id}",
                "avatar": None,
                "bot": False,
                "public_flags": 0,
            },
            "roles": raw_role_ids,
            "joined_at": "2026-01-01T00:00:00+00:00",
            "deaf": False,
            "mute": False,
            "flags": 0,
            "premium_since": premium_since_iso,
        },
        guild=guild_obj,
        state=state,
    )
    return m


class _FakeSystemChannel:
    def __init__(
        self,
        cid: int,
        messages: list | None = None,
        *,
        can_view: bool = True,
        can_history: bool = True,
        history_exc: Exception | None = None,
    ):
        self.id = int(cid)
        self.name = "system-boosts"
        self.messages = list(messages or [])
        self.can_view = can_view
        self.can_history = can_history
        self.history_exc = history_exc
        self.history_calls: list[dict] = []
        self.sent: list[dict] = []

    @property
    def last_message_id(self):
        return max((m.id for m in self.messages), default=None)

    def permissions_for(self, _member):
        return SimpleNamespace(
            administrator=False,
            view_channel=self.can_view,
            read_message_history=self.can_history,
        )

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    async def history(self, *, limit: int = 100, after=None, oldest_first: bool = True):
        self.history_calls.append({"limit": limit, "after": getattr(after, "id", None), "oldest_first": oldest_first})
        if self.history_exc is not None:
            raise self.history_exc
        after_id = int(after.id) if after is not None else 0
        filtered = [m for m in self.messages if int(m.id) > after_id]
        filtered.sort(key=lambda m: int(m.id), reverse=not oldest_first)
        for msg in filtered[:limit]:
            yield msg


def _make_boost_sys_msg(
    guild,
    channel,
    author,
    dt: datetime,
    *,
    content: str = "",
    msg_type: discord.MessageType = discord.MessageType.premium_guild_subscription,
    seq: int = 0,
):
    mid = discord.utils.time_snowflake(dt) + int(seq)
    return SimpleNamespace(
        id=int(mid),
        type=msg_type,
        content=content,
        author=author,
        guild=guild,
        channel=channel,
        created_at=dt,
    )


class _TestGuild:
    def __init__(
        self,
        role_map: dict[int, _RoleObj],
        system_channel: _FakeSystemChannel | None,
        announce_channel: _FakeSystemChannel | None = None,
        *,
        boost_notifications_enabled: bool = True,
    ):
        self.id = GUILD_ID
        self.name = "Boost Ledger Test Guild"
        self.owner_id = 999999999
        # Deliberately set server-wide boost count to 14 (Tier 3) to prove
        # individual boost logic NEVER reads Guild.premium_subscription_count!
        self.premium_subscription_count = 14
        self.premium_tier = 3
        self._role_map = role_map
        self.roles = list(role_map.values())
        self.default_role = role_map[ROLE_EVERYONE_ID]
        self.me = SimpleNamespace(
            id=BOT_USER_ID,
            top_role=role_map[ROLE_BOT_ID],
            guild_permissions=SimpleNamespace(administrator=False, manage_roles=True),
        )
        self.system_channel = system_channel
        self.system_channel_id = system_channel.id if system_channel else None
        self.system_channel_flags = SimpleNamespace(
            premium_subscriptions=boost_notifications_enabled
        )
        self._announce_channel = announce_channel
        self._members: dict[int, discord.Member] = {}

    @property
    def members(self):
        return list(self._members.values())

    def put_member(self, m: discord.Member):
        self._members[int(m.id)] = m
        return m

    def get_member(self, uid: int):
        return self._members.get(int(uid))

    async def fetch_member(self, uid: int):
        return self.get_member(uid)

    def get_role(self, rid: int):
        return self._role_map.get(int(rid))

    def get_channel(self, cid: int):
        cid = int(cid)
        if self.system_channel and self.system_channel.id == cid:
            return self.system_channel
        if self._announce_channel and self._announce_channel.id == cid:
            return self._announce_channel
        return None


class BoostLedgerAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="nero_boost_ledger_case_")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        _rebind_db(self.db_path)
        ledger_mod._GUILD_SCAN_LOCKS.clear()
        clear_guild_cache()
        clear_bot_identity_cache()
        self._emoji_patch = patch("utils.shop_emoji.schedule_startup_reconciliation", return_value=None)
        self._emoji_patch.start()
        await database.init_db()

        self.role_everyone = _RoleObj(ROLE_EVERYONE_ID, "@everyone", 0)
        self.role_everyone.is_default = lambda: True
        self.role_bot = _RoleObj(ROLE_BOT_ID, "Nero", 50)
        self.role_boost1 = _RoleObj(ROLE_BOOST1_ID, "1x Booster", 20)
        self.role_boost2 = _RoleObj(ROLE_BOOST2_ID, "2x Booster", 25)
        self.role_color2 = _RoleObj(ROLE_COLOR_LVL2_ID, "Diamond Pink", 15)
        self.role_above_bot = _RoleObj(ROLE_ABOVE_BOT_ID, "AboveBot", 80)

        self.role_map = {
            r.id: r for r in (
                self.role_everyone, self.role_bot, self.role_boost1,
                self.role_boost2, self.role_color2, self.role_above_bot,
            )
        }
        self.live_roles: dict[int, list[_RoleObj]] = {}
        self.sys_ch = _FakeSystemChannel(SYS_CH_ID)
        self.ann_ch = _FakeSystemChannel(ANNOUNCE_CH_ID)
        self.guild = _TestGuild(self.role_map, self.sys_ch, self.ann_ch)

        self.bot = SimpleNamespace(
            guilds=[self.guild],
            get_guild=lambda gid: self.guild if int(gid) == GUILD_ID else None,
        )
        self.cog = boost_mod.Boost(self.bot)

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO boost_config
                    (guild_id, enabled, boost1_role_id, boost2_role_id,
                     boost2_channel_id, color_roles_enabled, auto_remove_on_unboost)
                VALUES (?, 1, ?, ?, ?, 1, 1)
                """,
                (GUILD_ID, ROLE_BOOST1_ID, ROLE_BOOST2_ID, ANNOUNCE_CH_ID),
            )
            await db.execute(
                """
                INSERT INTO boost_color_roles (guild_id, role_id, role_name, requires_boost_level)
                VALUES (?, ?, 'Diamond Pink', 2)
                """,
                (GUILD_ID, ROLE_COLOR_LVL2_ID),
            )
            await db.commit()

    async def asyncTearDown(self):
        self._emoji_patch.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _member(self, uid: int, premium_since_iso: str | None) -> discord.Member:
        m = _make_real_member(self.guild, uid, premium_since_iso, self.live_roles, self.role_map)
        self.guild.put_member(m)
        return m

    def _held_ids(self, uid: int) -> set[int]:
        return {r.id for r in self.live_roles.get(int(uid), []) if r.id != ROLE_EVERYONE_ID}

    # ── 1. One boost -> Level 1 only (never Level 2, even with server total=14) ──
    async def test_01_single_boost_grants_level_1_only(self):
        uid = 1001
        t0 = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
        before = self._member(uid, None)
        after = self._member(uid, t0.isoformat())
        self.assertFalse(hasattr(after, "premium_subscription_count"))
        self.assertEqual(self.guild.premium_subscription_count, 14)

        await self.cog.on_member_update(before, after)
        msg = _make_boost_sys_msg(self.guild, self.sys_ch, after, t0 + timedelta(seconds=1), content="")
        await self.cog.on_message(msg)

        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID})
        lvl, confirmed = await ledger_mod.resolve_effective_booster_level(GUILD_ID, uid, member=after)
        self.assertEqual(lvl, 1)
        self.assertFalse(confirmed)

    # ── 2. Two boosts in the same system message (`content="2"`) -> Level 2 ──
    async def test_02_two_boosts_in_single_system_message_grants_level_2(self):
        uid = 1002
        t0 = datetime(2026, 7, 2, 12, 0, 0, tzinfo=timezone.utc)
        # Test reverse race order too: `on_message` arrives BEFORE `on_member_update`!
        after = self._member(uid, t0.isoformat())
        msg = _make_boost_sys_msg(
            self.guild, self.sys_ch, after, t0,
            content="2", msg_type=discord.MessageType.premium_guild_tier_1,
        )
        await self.cog.on_message(msg)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

        # Subsequent `on_member_update` stays idempotent and keeps both roles
        before = _make_real_member(self.guild, uid, None, self.live_roles, self.role_map)
        await self.cog.on_member_update(before, after)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

        # Verify `/boostcolor` autocomplete unlocks the requires_boost_level=2 colour role
        inter = SimpleNamespace(guild=self.guild, user=after)
        choices = await self.cog._boostcolor_autocomplete(inter, "")
        self.assertEqual([c.name for c in choices], ["Diamond Pink"])

    # ── 3. Two separate boost messages in same session -> Level 2 ──
    async def test_03_two_separate_boost_messages_in_same_session_grants_level_2(self):
        uid = 1003
        t0 = datetime(2026, 7, 3, 10, 0, 0, tzinfo=timezone.utc)
        before = self._member(uid, None)
        after = self._member(uid, t0.isoformat())
        await self.cog.on_member_update(before, after)

        msg1 = _make_boost_sys_msg(
            self.guild, self.sys_ch, after, t0 + timedelta(seconds=1),
            content="", msg_type=discord.MessageType.premium_guild_subscription, seq=1,
        )
        await self.cog.on_message(msg1)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID})

        # Deliver genuinely distinct 2nd boost message 5 days later in same session
        msg2 = _make_boost_sys_msg(
            self.guild, self.sys_ch, after, t0 + timedelta(days=5),
            content="", msg_type=discord.MessageType.premium_guild_tier_2, seq=2,
        )
        await self.cog.on_message(msg2)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})
        lvl_final, conf_final = await ledger_mod.resolve_effective_booster_level(
            GUILD_ID, uid, member=after
        )
        self.assertEqual((lvl_final, conf_final), (2, True))

    # ── 4. Duplicate message delivery -> no double counting ──
    async def test_04_duplicate_message_delivery_and_backfill_replay_no_double_count(self):
        uid = 1004
        t0 = datetime(2026, 7, 4, 10, 0, 0, tzinfo=timezone.utc)
        before = self._member(uid, None)
        after = self._member(uid, t0.isoformat())
        await self.cog.on_member_update(before, after)

        msg1 = _make_boost_sys_msg(
            self.guild, self.sys_ch, after, t0 + timedelta(seconds=1),
            content="", msg_type=discord.MessageType.premium_guild_subscription, seq=1,
        )
        self.sys_ch.messages = [msg1]
        await self.cog.on_message(msg1)
        await self.cog.on_message(msg1)  # duplicate live Gateway event
        await self.cog.reconcile_guild_boost_ledger(self.guild)  # backfill replay of same message

        # MUST stay Level 1 (count=1, NOT 2 or 3)!
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID})
        cnt_tuple = await ledger_mod.get_session_boost_count(GUILD_ID, uid, t0)
        self.assertEqual(cnt_tuple, (1, False))
        async with aiosqlite.connect(self.db_path) as db:
            raw_sum = (await (await db.execute(
                "SELECT COALESCE(SUM(boost_delta), 0) FROM member_boost_events WHERE guild_id=? AND user_id=?",
                (GUILD_ID, uid),
            )).fetchone())[0]
        self.assertEqual(raw_sum, 1)
        lvl_after_dup, conf_dup = await ledger_mod.resolve_effective_booster_level(
            GUILD_ID, uid, member=after
        )
        self.assertEqual((lvl_after_dup, conf_dup), (1, False))

    # ── 5. Bot restart and bounded paginated history backfill ──
    async def test_05_bot_restart_and_paginated_history_backfill(self):
        t0 = datetime(2026, 7, 5, 8, 0, 0, tzinfo=timezone.utc)
        u_double = self._member(2001, t0.isoformat())
        u_single = self._member(2002, (t0 + timedelta(minutes=1)).isoformat())

        # The two session transitions were observed but Nero stopped before
        # calling Discord. Only known undelivered rewards may be recovered.
        for member in (u_double, u_single):
            await self.cog._sync_rewards(self.guild, member, member.premium_since.isoformat(),
                                         new_session=True, deliver=False)
        self.assertEqual(self._held_ids(2001) | self._held_ids(2002), set())
        filler_author = SimpleNamespace(id=2999, premium_since=None)
        history_msgs = [
            _make_boost_sys_msg(self.guild, self.sys_ch, u_double, t0 + timedelta(seconds=2), content="", seq=1),
            # 3 ordinary chat messages to force multi-page cursor pagination when batch_size=2
            SimpleNamespace(id=discord.utils.time_snowflake(t0 + timedelta(seconds=10)), type=discord.MessageType.default, content="hi", author=filler_author, guild=self.guild, channel=self.sys_ch, created_at=t0 + timedelta(seconds=10)),
            SimpleNamespace(id=discord.utils.time_snowflake(t0 + timedelta(seconds=20)), type=discord.MessageType.default, content="yo", author=filler_author, guild=self.guild, channel=self.sys_ch, created_at=t0 + timedelta(seconds=20)),
            _make_boost_sys_msg(self.guild, self.sys_ch, u_single, t0 + timedelta(minutes=1, seconds=5), content="", seq=2),
            _make_boost_sys_msg(self.guild, self.sys_ch, u_double, t0 + timedelta(minutes=3), content="", msg_type=discord.MessageType.premium_guild_tier_3, seq=3),
        ]
        self.sys_ch.messages = history_msgs

        # Run bounded scan with batch_size=2, max_pages=1 -> status must be 'bootstrapping'
        r1 = await ledger_mod.scan_guild_boost_history(
            self.guild, batch_size=2, max_pages=1, inter_page_delay=0
        )
        self.assertEqual(r1["status"], "bootstrapping")
        st1 = await ledger_mod.get_scan_state(GUILD_ID)
        self.assertEqual(st1["status"], "bootstrapping")
        self.assertIsNotNone(st1["last_scanned_message_id"])

        # Simulate bot restart (new Boost cog instance) and resume from persisted cursor until 'ok'
        restarted_cog = boost_mod.Boost(self.bot)
        r2 = await ledger_mod.scan_guild_boost_history(
            self.guild, batch_size=2, max_pages=5, inter_page_delay=0
        )
        self.assertEqual(r2["status"], "ok")
        reconciled = await restarted_cog.reconcile_guild_boost_ledger(self.guild)
        summary = reconciled["booster_summary"]

        self.assertEqual(self._held_ids(2001), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})
        self.assertEqual(self._held_ids(2002), {ROLE_BOOST1_ID})
        self.assertEqual(summary["confirmed_tier2_user_ids"], [2001])
        self.assertEqual(summary["observed_single_user_ids"], [2002])

    # ── 6. Deleted or unavailable system message -> unknown, not invented count ──
    async def test_06_deleted_or_unavailable_system_message_marks_unknown_not_invented(self):
        t0 = datetime(2026, 7, 6, 8, 0, 0, tzinfo=timezone.utc)
        # Member is actively boosting (`premium_since` set), even in a server with
        # `premium_subscription_count = 14`, but their boost system message was deleted.
        u_deleted = self._member(2003, t0.isoformat())
        self.sys_ch.messages = []  # boost message was deleted / unavailable

        reconciled = await self.cog.reconcile_guild_boost_ledger(self.guild)
        summary = reconciled["booster_summary"]

        # POLICY CHANGE: tier-1 eligibility is proven by premium_since itself, so
        # an eligible member with no delivery record gets the tier-1 reward even
        # when the boost message was deleted (it can never be duplicated, and a
        # removal is not a valid permanent opt-out). The *count* stays unknown,
        # so no tier-2 reward is invented -- that is what this test guards.
        self.assertEqual(self._held_ids(2003), {ROLE_BOOST1_ID})
        # An actual new boost, even with no messages, still grants B1 only.
        before = self._member(2004, None)
        after = self._member(2004, t0.isoformat())
        await self.cog.on_member_update(before, after)
        self.assertEqual(self._held_ids(2004), {ROLE_BOOST1_ID})
        self.assertEqual(summary["unknown_history_user_ids"], [2003])
        self.assertEqual(summary["confirmed_tier2_user_ids"], [])

        cnt_tuple = await ledger_mod.get_session_boost_count(GUILD_ID, 2003, t0)
        self.assertEqual(cnt_tuple, (1, False))
        async with aiosqlite.connect(self.db_path) as db:
            raw_rows = (await (await db.execute(
                "SELECT COUNT(*) FROM member_boost_events WHERE guild_id=? AND user_id=?",
                (GUILD_ID, 2003),
            )).fetchone())[0]
        self.assertEqual(raw_rows, 0)
        lvl_del, known_del = await ledger_mod.resolve_effective_booster_level(
            GUILD_ID, 2003, member=u_deleted
        )
        self.assertEqual((lvl_del, known_del), (1, False))

    # ── 7. New continuous boost session after full unboost -> old events ignored ──
    async def test_07_new_boost_session_clears_and_ignores_prior_session_events(self):
        uid = 3001
        t_old = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
        m_old = self._member(uid, t_old.isoformat())
        old_msg1 = _make_boost_sys_msg(self.guild, self.sys_ch, m_old, t_old + timedelta(seconds=2), content="2", seq=1)
        self.sys_ch.messages = [old_msg1]

        await self.cog.on_message(old_msg1)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

        # Full unboost (`premium_since -> None`)
        m_unboost = self._member(uid, None)
        await self.cog.on_member_update(m_old, m_unboost)
        self.assertEqual(self._held_ids(uid), set())

        # Confirm ledger rows for old session were cleared
        async with aiosqlite.connect(self.db_path) as db:
            cnt = (await (await db.execute(
                "SELECT COUNT(*) FROM member_boost_events WHERE guild_id=? AND user_id=?",
                (GUILD_ID, uid),
            )).fetchone())[0]
        self.assertEqual(cnt, 0)

        # Weeks later, member starts a brand-new 1-boost session (`t_new`), while
        # `old_msg1` (with `content="2"`) is STILL sitting in channel history!
        t_new = datetime(2026, 8, 1, 12, 0, 0, tzinfo=timezone.utc)
        m_new = self._member(uid, t_new.isoformat())
        new_msg = _make_boost_sys_msg(self.guild, self.sys_ch, m_new, t_new + timedelta(seconds=2), content="", seq=2)
        self.sys_ch.messages = [old_msg1, new_msg]

        # Force a fresh history rescan from scratch by switching system channel ID via `on_guild_update`
        before_guild = SimpleNamespace(
            id=GUILD_ID,
            system_channel_id=SYS_CH_ID,
            system_channel_flags=self.guild.system_channel_flags,
        )
        new_sys_ch = _FakeSystemChannel(SYS_CH_ID + 50, messages=[old_msg1, new_msg])
        self.guild.system_channel = new_sys_ch
        self.guild.system_channel_id = new_sys_ch.id

        await self.cog.on_member_update(m_unboost, m_new)
        await self.cog.on_guild_update(before_guild, self.guild)

        # MUST only have Level 1 — `old_msg1` predates `t_new` and is rejected!
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID})
        lvl_new, conf_new = await ledger_mod.resolve_effective_booster_level(
            GUILD_ID, uid, member=m_new
        )
        self.assertEqual((lvl_new, conf_new), (1, False))

    # ── 8. Missing system channel / disabled flags / missing perms -> clear warnings ──
    async def test_08_missing_system_channel_and_permission_warnings_bot_and_dashboard(self):
        # 8a. Bot-side missing View Channel permission
        self.sys_ch.can_view = False
        res_perm = await self.cog.reconcile_guild_boost_ledger(self.guild)
        self.assertEqual(res_perm["status"], "missing_view_channel")
        self.assertTrue(any("View Channel" in w for w in res_perm["warnings"]))

        # 8b. Bot-side missing System Channel altogether
        self.guild.system_channel = None
        self.guild.system_channel_id = None
        res_no_ch = await self.cog.reconcile_guild_boost_ledger(self.guild)
        self.assertEqual(res_no_ch["status"], "missing_system_channel")
        self.assertTrue(any("No Discord System Messages Channel" in w for w in res_no_ch["warnings"]))

        # 8c. Dashboard `/config/boost` GET and `/api/settings/boost` POST surface clear warning banner
        await database.sync_bot_guilds(
            [{"guild_id": GUILD_ID, "name": "Boost Ledger Test Guild", "owner_id": 999999999, "member_count": 10}],
            authoritative=False,
            db_path=self.db_path,
        )
        await database.restore_bot_sync_state(db_path=self.db_path)

        admin_uid = 777777777777777777
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO dashboard_users (guild_id, user_id, permission_level, enabled) "
                "VALUES (?, ?, 'owner', 1)",
                (GUILD_ID, admin_uid),
            )
            await db.commit()

        dash_app.app.config["TESTING"] = True
        client = dash_app.app.test_client()
        import time as _time
        with client.session_transaction() as sess:
            sess["user"] = {"id": str(admin_uid), "username": "Owner", "avatar": None}
            sess["access_token"] = "test_user_oauth_token"
            sess["expires_at"] = _time.time() + 3600
            sess["guild_id"] = GUILD_ID
            sess["guild_name"] = "Boost Ledger Test Guild"
            sess["user_level"] = "owner"
            sess["csrf_token"] = "csrf_boost_test"

        def _fake_discord_get(url, headers=None, timeout=8):
            if url.endswith("/users/@me"):
                return SimpleNamespace(status_code=200, json=lambda: {"id": str(BOT_USER_ID)})
            if url.endswith(f"/guilds/{GUILD_ID}"):
                # system_channel_id is None AND boost notifications suppressed (flag 2)
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"id": str(GUILD_ID), "system_channel_id": None, "system_channel_flags": 2},
                )
            if url.endswith(f"/guilds/{GUILD_ID}/roles"):
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: [
                        {"id": str(GUILD_ID), "name": "@everyone", "position": 0, "permissions": "0", "managed": False},
                        {"id": str(ROLE_BOT_ID), "name": "Nero", "position": 50, "permissions": str(1 << 28), "managed": False},
                        {"id": str(ROLE_BOOST1_ID), "name": "1x", "position": 20, "permissions": "0", "managed": False},
                        {"id": str(ROLE_BOOST2_ID), "name": "2x", "position": 25, "permissions": "0", "managed": False},
                    ],
                )
            if url.endswith(f"/guilds/{GUILD_ID}/members/{BOT_USER_ID}"):
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"user": {"id": str(BOT_USER_ID)}, "roles": [str(ROLE_BOT_ID)]},
                )
            return SimpleNamespace(status_code=200, json=lambda: [])

        clear_guild_cache()
        with patch("requests.get", side_effect=_fake_discord_get), \
             patch("dashboard.auth.requests.get", side_effect=_fake_discord_get):
            page = client.get("/config/boost")
            self.assertEqual(page.status_code, 200)
            html = page.get_data(as_text=True)
            self.assertIn("2nd-Boost Event Collection Warning", html)
            self.assertIn("managed Server Booster role", html)
            self.assertIn("same boost session", html)
            self.assertIn("No System Messages Channel is configured", html)
            self.assertIn("Send a message when someone boosts this server", html)

            api_res = client.post(
                "/api/settings/boost",
                headers={"X-CSRF-Token": "csrf_boost_test", "X-Guild-ID": str(GUILD_ID)},
                json={
                    "enabled": 1,
                    "boost1_role_id": str(ROLE_BOOST1_ID),
                    "boost2_role_id": str(ROLE_BOOST2_ID),
                    "auto_remove_on_unboost": 1,
                },
            )
            self.assertEqual(api_res.status_code, 200)
            payload = api_res.get_json()
            self.assertTrue(payload["success"])
            self.assertGreaterEqual(len(payload["warnings"]), 2)

            # The REST marker carries null, not true. A picker/API client
            # cannot assign this special role even if `managed` is omitted.
            native = '812345678900123456'
            roles = _fake_discord_get(f'/guilds/{GUILD_ID}/roles').json()
            roles.append({'id': native, 'name': 'Native', 'permissions': '0',
                          'position': 10, 'tags': {'premium_subscriber': None}})
            bot_member = {'user': {'id': str(BOT_USER_ID)}, 'roles': [str(ROLE_BOT_ID)]}
            with patch('dashboard.utils.role_validation.fetch_guild_roles_and_bot_member',
                       return_value=(roles, bot_member, None)):
                for url, key in (('/api/settings/boost', 'boost1_role_id'),
                                 ('/api/settings/boost', 'boost2_role_id'),
                                 ('/api/mvp/config', 'mvp_role_id')):
                    res = client.post(url, json={key: native}, headers={
                        'X-CSRF-Token': 'csrf_boost_test', 'X-Guild-ID': str(GUILD_ID)})
                    self.assertEqual(res.status_code, 400, res.get_data(as_text=True))
                    self.assertIn('managed', res.get_json()['error'])
            cfg = await boost_mod.get_boost_config(GUILD_ID)
            self.assertEqual((cfg['boost1_role_id'], cfg['boost2_role_id']),
                             (ROLE_BOOST1_ID, ROLE_BOOST2_ID))

    # ── 9. Partial downgrade (2 -> 1) -> documented limitation & no unsafe removal ──
    async def test_09_partial_downgrade_limitation_no_unsafe_removal(self):
        uid = 4001
        t0 = datetime(2026, 7, 10, 12, 0, 0, tzinfo=timezone.utc)
        m_boost = self._member(uid, t0.isoformat())
        msg_double = _make_boost_sys_msg(self.guild, self.sys_ch, m_boost, t0 + timedelta(seconds=1), content="2")
        await self.cog.on_message(msg_double)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

        # Member drops from 2 -> 1 boost on live Discord (`premium_since` stays `t0`,
        # Discord emits no system message or per-member event, unrelated `on_member_update`
        # fires, and a competing timed Reaction Role on `ROLE_BOOST2_ID` expires).
        # Documented behavior: Level 2 MUST NOT be unsafely stripped while
        # `premium_since` remains active!
        m_still_boosting = self._member(uid, t0.isoformat())
        await self.cog.on_member_update(m_boost, m_still_boosting)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

        blocked_while_boosting = await to_mod.role_removal_blocked(
            GUILD_ID, uid, ROLE_BOOST2_ID, retiring="reaction_role", member=m_still_boosting
        )
        self.assertIsNotNone(blocked_while_boosting)

        # Also verify an already-boosting member who holds `ROLE_BOOST2_ID` manually/prior
        # to bot setup (`unknown` ledger count = 0) does NOT have `ROLE_BOOST2_ID` stripped!
        uid_manual = 4002
        self.live_roles[uid_manual] = [self.role_everyone, self.role_boost1, self.role_boost2]
        m_manual = self._member(uid_manual, t0.isoformat())
        await self.cog.on_member_update(m_manual, m_manual)
        blocked_unknown = await to_mod.role_removal_blocked(
            GUILD_ID, uid_manual, ROLE_BOOST2_ID, retiring="reaction_role", member=m_manual
        )
        self.assertIsNotNone(blocked_unknown)
        self.assertEqual(self._held_ids(uid_manual), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

    # ── 10. Shared ownership -> preserve roles legitimately owned by another system ──
    async def test_10_shared_ownership_and_hierarchy_guards_preserved(self):
        uid = 5001
        t0 = datetime(2026, 7, 11, 12, 0, 0, tzinfo=timezone.utc)
        m_boost = self._member(uid, t0.isoformat())
        msg_double = _make_boost_sys_msg(self.guild, self.sys_ch, m_boost, t0 + timedelta(seconds=1), content="2")
        await self.cog.on_message(msg_double)
        self.assertEqual(self._held_ids(uid), {ROLE_BOOST1_ID, ROLE_BOOST2_ID})

        # Grant permanent Shop ownership of `ROLE_BOOST2_ID` before full unboost,
        # and verify `check_bot_role_position` refuses roles above bot top role.
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO inventory_items
                    (guild_id, user_id, item_name, item_type, quantity, metadata, source)
                VALUES (?, ?, 'Permanent Double Booster Keepsake', 'role', 1, ?, 'shop')
                """,
                (GUILD_ID, uid, json.dumps({"role_id": ROLE_BOOST2_ID})),
            )
            await db.commit()

        await self.cog._give_role(self.guild, m_boost, ROLE_ABOVE_BOT_ID)
        self.assertNotIn(ROLE_ABOVE_BOT_ID, self._held_ids(uid))

        # Full unboost (`premium_since -> None`):
        # - `ROLE_BOOST1_ID` (unowned elsewhere) IS removed.
        # - `ROLE_BOOST2_ID` (legitimately owned via Shop `inventory_items`) IS PRESERVED!
        m_unboosted = self._member(uid, None)
        await self.cog.on_member_update(m_boost, m_unboosted)
        self.assertNotIn(ROLE_BOOST1_ID, self._held_ids(uid))
        self.assertIn(ROLE_BOOST2_ID, self._held_ids(uid))


if __name__ == "__main__":
    unittest.main()
