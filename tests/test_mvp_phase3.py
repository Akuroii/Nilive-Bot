"""MVP acceptance tests: isolated SQLite, real settle/payout/reward paths.

Discord objects are small fakes; every payout, ledger, history and cycle
assertion is read back from the database. Live role assignment and the real
announcement are NOT proven here.
Run: PYTHONPATH=$PWD python3 -m pytest -q tests/test_mvp_phase3.py
"""
from __future__ import annotations

import asyncio
import contextlib
import discord
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ["OWNER_ID"] = "1"
os.environ.setdefault("SECRET_KEY", "isolated-test-only")
os.environ["DATABASE_PATH"] = f"/tmp/nilive-mvp-import-{os.getpid()}.sqlite"

import aiosqlite
import database
import cogs.mvp  # noqa: F401
from cogs import activity_engine
import utils.currency, utils.economy_safe, utils.equip_engine, utils.ledger  # noqa: E401,F401
import utils.mvp_engine, utils.prestige, utils.reward_engine, utils.timed_ownership  # noqa: E401,F401
import utils.daily_engine, utils.inventory, utils.level_claims, utils.level_ops  # noqa: E401,F401
import utils.pending_rewards, utils.permissions, utils.streak_notifications  # noqa: E401,F401
import utils.streak_settings, utils.xp_calculator, utils.shop_validation  # noqa: E401,F401
import dashboard.api.mvp  # noqa: F401
from utils import mvp_engine, mvp_roles, prestige
from utils.timezone import CAIRO_TZ

G1, G2 = 1280983591148584971, 1405993421167919336
T0 = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


class FakeRole:
    def __init__(self, role_id):
        self.id = role_id
        self.position = 1
        self.managed = False


class FakeMember:
    def __init__(self, guild, user_id, events, boosting=False):
        self.id, self.guild, self.roles = user_id, guild, []
        self.display_name, self.display_avatar = f"user{user_id}", None
        self.premium_since = None
        self._events = events

    async def add_roles(self, role, reason=None):
        self._events.append(("role", self.id))
        self.roles.append(role)

    async def remove_roles(self, role, reason=None):
        self.roles.remove(role)


class FakeChannel:
    def __init__(self, events):
        self.sent, self._events = [], events

    async def send(self, **kw):
        self._events.append(("announce",))
        self.sent.append(kw)


class FakeGuild:
    def __init__(self, guild_id, events, role_id=None, channel=True):
        self.id, self.members_by_id = guild_id, {}
        self.events = events
        self.role = FakeRole(role_id) if role_id else None
        self.channel = FakeChannel(events) if channel else None
        self.member_count = 0
        self.me = SimpleNamespace(top_role=SimpleNamespace(position=10), guild_permissions=SimpleNamespace(
            administrator=False, manage_roles=True))

    @property
    def members(self):
        return list(self.members_by_id.values())

    def add(self, user_id):
        self.members_by_id[user_id] = FakeMember(self, user_id, self.events)
        self.member_count = len(self.members_by_id)
        return self.members_by_id[user_id]

    def get_member(self, user_id):
        return self.members_by_id.get(user_id)

    async def fetch_member(self, user_id):
        if user_id not in self.members_by_id:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"),
                                   {"code": 10007, "message": "Unknown Member"})
        return self.get_member(user_id)

    def get_role(self, role_id):
        return self.role if self.role and self.role.id == role_id else None

    def get_channel(self, channel_id):
        return self.channel


class FakeBot:
    def __init__(self, *guilds):
        self._g = {g.id: g for g in guilds}
        self.guilds = list(guilds)

    def get_guild(self, guild_id):
        return self._g.get(guild_id)


class MvpPhase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory(prefix="nilive-mvp-")
        self.db_path = str(Path(self.tmp.name) / "iso.sqlite")
        original = database.DB_PATH
        self._patches = []
        for mod in list(sys.modules.values()):
            if mod is not None and getattr(mod, "DB_PATH", None) == original:
                p = patch.object(mod, "DB_PATH", self.db_path)
                p.start()
                self._patches.append(p)
        await database.init_db()
        self.events = []

    async def asyncTearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self.tmp.cleanup()

    async def q(self, sql, args=()):
        async with aiosqlite.connect(self.db_path) as db:
            return await (await db.execute(sql, args)).fetchall()

    async def x(self, sql, args=()):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(sql, args)
            await db.commit()

    async def configure(self, guild, *, ranks=3, rewards=(300, 200, 100), hours=6,
                        min_words=0, chat_w=1.0, voice_w=2.0, role=777, channel=888):
        await self.x(
            "INSERT OR REPLACE INTO mvp_config (guild_id, mvp_role_id, announce_channel_id, "
            "cycle_hours, chat_word_weight, voice_minute_weight, enabled, winner_ranks, "
            "rank_rewards, min_activity_words) VALUES (?,?,?,?,?,?,1,?,?,?)",
            (guild, role, channel, hours, chat_w, voice_w, ranks, json.dumps(list(rewards)), min_words))

    async def score(self, guild, user, points, *, at=T0, hours=6):
        await mvp_engine.record_activity(guild, user, message_score=points, now=at, cycle_hours=hours)

    async def balance(self, guild, user):
        r = await self.q("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (guild, user))
        return r[0][0] if r else 0

    def make_guild(self, gid, users, **kw):
        g = FakeGuild(gid, self.events, **kw)
        for u in users:
            g.add(u)
        return g

    async def settle(self, guild, when, **kw):
        bot = FakeBot(guild)
        with contextlib.redirect_stdout(io.StringIO()):
            return await mvp_engine.settle_cycle(bot, guild, now=when, **kw)

    # ── ranking ──
    def test_rank_winners_ties_share_rank_and_n_counts_ranks(self):
        rows = [(1, 200, "a"), (2, 150, "b"), (3, 150, "c"), (4, 120, "d"), (5, 90, "e")]
        w = mvp_engine.rank_winners(rows, 3, 0, lambda u: True)
        self.assertEqual([(x["rank"], x["user_id"]) for x in w],
                         [(1, 1), (2, 2), (2, 3), (3, 4)])       # 4 winners for N=3

    def test_left_member_skipped_and_threshold_applied_before_ranking(self):
        rows = [(1, 500, ""), (2, 400, ""), (3, 300, ""), (4, 20, "")]
        w = mvp_engine.rank_winners(rows, 2, 0, lambda u: u != 1)   # top scorer left
        self.assertEqual([(x["rank"], x["user_id"]) for x in w], [(1, 2), (2, 3)])
        w = mvp_engine.rank_winners(rows, 3, 100, lambda u: True)   # 20 < 100 filtered
        self.assertEqual([x["user_id"] for x in w], [1, 2, 3])
        self.assertEqual(mvp_engine.rank_winners([(9, 2, "")], 3, 50, lambda u: True), [])

    async def test_threshold_uses_each_guilds_chat_weight(self):
        await self.configure(G1, min_words=100, chat_w=1.0, voice_w=2.0)
        await self.configure(G2, min_words=100, chat_w=3.0, voice_w=1.5)
        c1, c2 = await mvp_engine.get_config(G1), await mvp_engine.get_config(G2)
        self.assertEqual((mvp_engine.threshold_points(c1), mvp_engine.threshold_points(c2)), (100, 300))
        self.assertEqual(mvp_engine.threshold_voice_minutes(c1), 50)      # 100 / 2.0
        self.assertEqual(mvp_engine.threshold_voice_minutes(c2), 200)     # 300 / 1.5

    # ── cycle boundaries ──
    async def test_cycle_uses_configured_hours_on_cairo_grid(self):
        await self.configure(G1, hours=3)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 10, hours=3)
        # First event at 14:00 Cairo, in the 12:00–15:00 interval.
        boundary = datetime(2026, 11, 18, 13, tzinfo=timezone.utc)
        self.assertIsNone(await self.settle(g, boundary - timedelta(microseconds=1)))
        done = await self.settle(g, boundary)
        self.assertEqual(done["cycle_end"], boundary.isoformat())
        self.assertEqual([w["user_id"] for w in done["winners"]], [1])
        start = (await self.q("SELECT cycle_start FROM mvp_cycle_state WHERE guild_id=?", (G1,)))[0][0]
        self.assertEqual(start, boundary.isoformat())
        self.assertEqual(done["next_end"], (boundary + timedelta(hours=3)).isoformat())

    # ── payout: amounts follow config, ties, roles, announcement ──
    async def test_ranked_payout_ties_roles_and_announcement(self):
        await self.configure(G1, ranks=3, rewards=(300, 200, 100))
        g = self.make_guild(G1, [1, 2, 3, 4, 5], role_id=777)
        for u, pts in ((1, 200), (2, 150), (3, 150), (4, 120), (5, 90)):
            await self.score(G1, u, pts)
        done = await self.settle(g, T0 + timedelta(hours=6))
        self.assertEqual([(w["rank"], w["user_id"]) for w in done["winners"]],
                         [(1, 1), (2, 2), (2, 3), (3, 4)])
        self.assertEqual([await self.balance(G1, u) for u in (1, 2, 3, 4, 5)], [300, 200, 200, 100, 0])
        pay = await self.q("SELECT rank,user_id,coins_base,coins_credited FROM mvp_payouts "
                           "WHERE guild_id=? ORDER BY rank,user_id", (G1,))
        self.assertEqual(pay, [(1, 1, 300, 300), (2, 2, 200, 200), (2, 3, 200, 200), (3, 4, 100, 100)])
        hist = await self.q("SELECT user_id,rank,score FROM mvp_history WHERE guild_id=? "
                            "ORDER BY rank,user_id", (G1,))
        self.assertEqual(hist, [(1, 1, 200), (2, 2, 150), (3, 2, 150), (4, 3, 120)])
        self.assertEqual(len(await self.q("SELECT 1 FROM transaction_ledger WHERE guild_id=? "
                                          "AND source='mvp'", (G1,))), 4)
        # roles for every winner, none for the rest, all BEFORE the announcement
        for u in (1, 2, 3, 4):
            self.assertIn(g.role, g.members_by_id[u].roles)
        self.assertEqual(g.members_by_id[5].roles, [])
        kinds = [e[0] for e in self.events]
        self.assertEqual(kinds, ["role"] * 4 + ["announce"])
        # exactly one announcement: role mention above the embed, role-only mentions
        self.assertEqual(len(g.channel.sent), 1)
        msg = g.channel.sent[0]
        self.assertEqual(msg["content"], "<@&777>")
        self.assertEqual(msg["embed"].title, "🏆 MVP Winners")
        self.assertEqual(msg["embed"].description.split("\n"),
                         ["1- <@1>", "2- <@2>", "2- <@3>", "3- <@4>"])
        self.assertEqual(msg["embed"].footer.text, "Next boundary: 2026-11-19 00:00 Cairo")
        am = msg["allowed_mentions"]
        self.assertFalse(am.everyone)
        self.assertFalse(am.users)
        self.assertEqual([r.id for r in am.roles], [777])

    async def test_payout_follows_dashboard_config_rank_count_and_amounts(self):
        await self.configure(G1, ranks=1, rewards=(50,))
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 10)
        await self.score(G1, 2, 9)
        await self.settle(g, T0 + timedelta(hours=6))
        self.assertEqual((await self.balance(G1, 1), await self.balance(G1, 2)), (50, 0))

    async def test_left_member_is_skipped_for_next_eligible(self):
        await self.configure(G1, ranks=1, rewards=(40,))
        g = self.make_guild(G1, [2, 3])                    # user 1 left the guild
        for u, pts in ((1, 900), (2, 80), (3, 70)):
            await self.score(G1, u, pts)
        done = await self.settle(g, T0 + timedelta(hours=6))
        self.assertEqual([w["user_id"] for w in done["winners"]], [2])
        self.assertEqual(await self.balance(G1, 1), 0)
        self.assertEqual(await self.balance(G1, 2), 40)

    async def test_minimum_activity_can_leave_cycle_without_winner(self):
        await self.configure(G1, min_words=100, chat_w=2.0)         # 200 points needed
        g = self.make_guild(G1, [1])
        await self.score(G1, 1, 199)
        done = await self.settle(g, T0 + timedelta(hours=6))
        self.assertEqual(done["winners"], [])
        self.assertEqual(await self.q("SELECT 1 FROM mvp_payouts"), [])
        self.assertEqual(g.channel.sent, [])                         # nothing announced
        self.assertEqual(await self.balance(G1, 1), 0)

    # ── guild isolation ──
    async def test_two_guilds_have_independent_config_and_cycles(self):
        await self.configure(G1, ranks=1, rewards=(475,), hours=6, role=777)
        await self.configure(G2, ranks=2, rewards=(1000, 500), hours=12, role=778)
        g1 = self.make_guild(G1, [1, 2], role_id=777)
        g2 = self.make_guild(G2, [1, 2], role_id=778)
        for g in (G1, G2):
            await self.score(g, 1, 50, hours=6 if g == G1 else 12)
            await self.score(g, 2, 40, hours=6 if g == G1 else 12)
        d1 = await self.settle(g1, T0 + timedelta(hours=6))
        self.assertIsNone(await self.settle(g2, T0 + timedelta(hours=6)))   # G2 not due (12h)
        self.assertEqual((await self.balance(G1, 1), await self.balance(G1, 2)), (475, 0))
        self.assertEqual((await self.balance(G2, 1), await self.balance(G2, 2)), (0, 0))
        d2 = await self.settle(g2, T0 + timedelta(hours=12))
        self.assertEqual((await self.balance(G2, 1), await self.balance(G2, 2)), (1000, 500))
        self.assertEqual(d1["cycle_hours"], 6)
        self.assertEqual(d2["cycle_hours"], 12)

    # ── idempotency, atomicity, no catch-up ──
    async def test_repeated_scheduler_execution_never_pays_twice(self):
        await self.configure(G1, ranks=1, rewards=(100,))
        g = self.make_guild(G1, [1])
        await self.score(G1, 1, 10)
        when = T0 + timedelta(hours=6)
        first = await self.settle(g, when)
        second = await self.settle(g, when)                   # same tick again
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(await self.balance(G1, 1), 100)
        self.assertEqual(len(await self.q("SELECT 1 FROM mvp_payouts")), 1)
        self.assertEqual(len(await self.q("SELECT 1 FROM mvp_history")), 1)

    async def test_payout_key_blocks_a_second_payment_for_the_same_rank_and_cycle(self):
        await self.configure(G1, ranks=1, rewards=(100,))
        await self.x("INSERT INTO mvp_payouts (guild_id,cycle_end,rank,user_id,coins_base) VALUES (?,?,?,?,?)",
                     (G1, "e", 1, 1, 100))
        with self.assertRaises(aiosqlite.IntegrityError):
            await self.x("INSERT INTO mvp_payouts (guild_id,cycle_end,rank,user_id,coins_base) VALUES (?,?,?,?,?)",
                         (G1, "e", 1, 1, 100))

    async def test_failure_mid_payout_rolls_everything_back_then_retry_pays_once(self):
        await self.configure(G1, ranks=2, rewards=(100, 50))
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 10)
        await self.score(G1, 2, 9)
        import utils.reward_engine as re_mod
        real = re_mod.give_reward
        calls = {"n": 0}

        async def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("boom")
            return await real(*a, **kw)
        when = T0 + timedelta(hours=6)
        with patch("utils.reward_engine.give_reward", flaky):
            with self.assertRaises(RuntimeError):
                await self.settle(g, when)
        self.assertEqual((await self.balance(G1, 1), await self.balance(G1, 2)), (0, 0))
        self.assertEqual(await self.q("SELECT 1 FROM mvp_payouts"), [])
        self.assertEqual(await self.q("SELECT 1 FROM mvp_history"), [])
        self.assertEqual(await self.q("SELECT 1 FROM transaction_ledger WHERE source='mvp'"), [])
        self.assertEqual(g.channel.sent, [])
        done = await self.settle(g, when)                      # retry succeeds, once
        self.assertEqual((await self.balance(G1, 1), await self.balance(G1, 2)), (100, 50))
        self.assertEqual(len(done["winners"]), 2)

    async def test_missed_cycles_are_not_paid_retroactively(self):
        await self.configure(G1, ranks=1, rewards=(100,), hours=6)
        g = self.make_guild(G1, [1])
        await self.score(G1, 1, 10)
        late = T0 + timedelta(hours=40, minutes=47)                       # bot was down ~6 cycles
        done = await self.settle(g, late)
        self.assertEqual(await self.balance(G1, 1), 100)      # ONE payout, for the open cycle
        start = (await self.q("SELECT cycle_start FROM mvp_cycle_state WHERE guild_id=?", (G1,)))[0][0]
        self.assertEqual(start, late.replace(minute=0).isoformat())  # 06:00 Cairo, no drift
        self.assertIsNone(await self.settle(g, late + timedelta(hours=1)))
        self.assertEqual(len(await self.q("SELECT 1 FROM mvp_payouts")), 1)

    # ── Prestige exactly once via reward_engine ──
    async def test_prestige_multiplier_applies_once_through_reward_engine(self):
        await self.configure(G1, ranks=1, rewards=(100,))
        await prestige.set_prestige_multipliers(G1, tiers={5: {"coins": 1.2, "diamonds": 1.1}})
        await self.x("INSERT INTO levels (guild_id,user_id,xp,level,prestige) VALUES (?,?,?,?,?)",
                     (G1, 1, 0, 0, 5))
        g = self.make_guild(G1, [1])
        await self.score(G1, 1, 10)
        done = await self.settle(g, T0 + timedelta(hours=6))
        self.assertEqual(done["winners"][0]["coins_credited"], 120)
        self.assertEqual(await self.balance(G1, 1), 120)
        self.assertEqual(await self.q("SELECT coins_base,coins_credited FROM mvp_payouts"), [(100, 120)])
        self.assertEqual(await self.q("SELECT amount FROM transaction_ledger WHERE source='mvp'"), [(120,)])
        # a member in a guild without Prestige gets the raw amount
        await self.configure(G2, ranks=1, rewards=(100,))
        g2 = self.make_guild(G2, [1])
        await self.score(G2, 1, 10)
        await self.settle(g2, T0 + timedelta(hours=6))
        self.assertEqual(await self.balance(G2, 1), 100)

    # ── existing data untouched / role entitlement ──
    async def test_mvp_scores_table_is_not_modified_and_entitlement_covers_all_winners(self):
        from utils.timed_ownership import mvp_role_entitled
        await self.x("INSERT INTO mvp_scores (guild_id,user_id,date,message_score,total_score) "
                     "VALUES (?,?,?,?,?)", (G1, 1, "2026-11-18", 5, 5))
        before = await self.q("SELECT * FROM mvp_scores")
        await self.configure(G1, ranks=1, rewards=(0,))       # tie for rank 1; 3rd is outside
        g = self.make_guild(G1, [1, 2, 3])
        for u, pts in ((1, 9), (2, 9), (3, 1)):
            await self.score(G1, u, pts)
        await self.settle(g, T0 + timedelta(hours=6))
        self.assertEqual(await self.q("SELECT * FROM mvp_scores"), before)
        self.assertTrue(await mvp_role_entitled(G1, 1, 777))
        self.assertTrue(await mvp_role_entitled(G1, 2, 777))     # tied winner also entitled
        self.assertFalse(await mvp_role_entitled(G1, 3, 777))

    async def board(self, at):
        async with aiosqlite.connect(self.db_path) as db:
            return await mvp_engine.active_scores(db, G1, now=at)

    async def test_late_0647_tick_routes_boundary_events_before_payout_and_anchors_noon(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        six = datetime(2026, 11, 18, 6, tzinfo=CAIRO_TZ).astimezone(timezone.utc)
        await self.score(G1, 1, 21, at=six - timedelta(microseconds=1))
        self.assertEqual(await self.board(six), [])  # even before scheduler wakes
        await self.score(G1, 2, 99, at=six)
        self.assertEqual(await self.board(six), [(2, 99, 0, 99, 1)])
        done = await self.settle(g, six + timedelta(minutes=47))
        self.assertEqual((done['cycle_start'], done['cycle_end'], done['next_end']),
                         tuple((six + timedelta(hours=n)).isoformat() for n in (-6, 0, 6)))
        self.assertEqual([w['user_id'] for w in done['winners']], [1])
        self.assertEqual(await self.balance(G1, 1), 300)
        self.assertFalse(await mvp_engine.record_activity(G1, 1, message_score=55, now=six-timedelta(seconds=1)))
        self.assertEqual(await self.q('SELECT user_id, total_score FROM mvp_cycle_scores ORDER BY user_id'),
                         [(1, 21), (2, 99)])
        self.assertEqual(await self.board(six + timedelta(hours=6)), [])

    async def test_force_0915_shortens_one_period_only_and_preserves_archive(self):
        await self.configure(G1, role=None)
        g = self.make_guild(G1, [1, 2])
        cut = datetime(2026, 11, 18, 9, 15, tzinfo=CAIRO_TZ).astimezone(timezone.utc)
        await self.score(G1, 1, 9, at=cut - timedelta(minutes=2))
        done = await self.settle(g, cut, force=True)
        self.assertEqual(done['cycle_end'], cut.isoformat())
        self.assertEqual(done['next_end'], '2026-11-18T10:00:00+00:00')
        self.assertEqual(await self.board(cut), [])
        await self.score(G1, 2, 4, at=cut)
        self.assertEqual(await self.board(cut), [(2, 4, 0, 4, 1)])
        self.assertIsNone(await self.settle(g, cut, force=True))
        second = await self.settle(g, T0)
        self.assertEqual(second['cycle_start'], cut.isoformat())
        self.assertEqual(await self.q('SELECT user_id, score FROM mvp_history ORDER BY id'), [(1, 9), (2, 4)])
        self.assertEqual(len(g.channel.sent), 2)

    def test_cairo_dst_and_non_divisor_grid(self):
        for local, elapsed in ((datetime(2026, 4, 24, 3), 5), (datetime(2026, 10, 29, 21), 7)):
            start, end = mvp_engine.cycle_bounds(local.replace(tzinfo=CAIRO_TZ), 6)
            self.assertEqual(end - start, timedelta(hours=elapsed))
            self.assertEqual(mvp_engine.cycle_bounds(end, 6)[0], end)
        for hours in (1, 5, 7, 27, 168):
            a, b = mvp_engine.cycle_bounds(T0, hours)
            self.assertLessEqual(a, T0)
            self.assertGreater(b, T0)
            self.assertEqual(b - a, timedelta(hours=hours))
            self.assertEqual(mvp_engine.cycle_bounds(b, hours)[0], b)

    async def test_legacy_start_duration_change_and_populated_backlog(self):
        await self.configure(G1, ranks=1, hours=3, role=None)
        g = self.make_guild(G1, [1, 2, 3])
        old = T0 + timedelta(minutes=7)  # legacy start off the grid, stored 6h
        await self.x('INSERT INTO mvp_cycle_state (guild_id, cycle_start, cycle_hours) VALUES (?,?,6)',
                     (G1, old.isoformat()))
        for uid, delta in ((1, 0), (2, 6), (3, 18)):
            await self.score(G1, uid, 12, at=old+timedelta(hours=delta), hours=3)
        self.assertIsNone(await self.settle(g, T0+timedelta(hours=1)))
        late = T0+timedelta(hours=31)
        results = [await self.settle(g, late) for _ in range(3)]
        self.assertEqual(results[0]['cycle_start'], old.isoformat())
        self.assertEqual(results[0]['cycle_end'], '2026-11-18T16:00:00+00:00')
        self.assertEqual([r['overdue'] for r in results], [True, True, False])
        self.assertIsNone(await self.settle(g, late))
        self.assertEqual(await self.q('SELECT user_id FROM mvp_payouts ORDER BY id'), [(1,), (2,), (3,)])
        self.assertEqual(await self.q('SELECT cycle_hours, last_settled_end FROM mvp_cycle_state'),
                         [(3, results[-1]['cycle_end'])])
        self.assertEqual(await self.board(late), [])

    async def test_snapshot_revalidated_after_external_await_then_competing_passes_pay_once(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 2)
        bot = FakeBot(g)
        when = T0 + timedelta(hours=5)
        async def credit_during_lookup(*args, **kwargs):
            # A separate SQLite writer can run here: no network under BEGIN IMMEDIATE.
            await self.score(G1, 2, 8)
            return 1.0
        with patch('utils.reward_engine.resolve_earn_multiplier', credit_during_lookup):
            self.assertIsNone(await self.settle(g, when))
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        results = await asyncio.gather(*(mvp_engine.settle_cycle(bot, g, now=when, force=force)
                                         for force in (False, True, False)))
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(await self.q('SELECT user_id,coins_credited FROM mvp_payouts'), [(2, 300)])
        self.assertEqual(await self.q("SELECT amount FROM transaction_ledger WHERE source='mvp'"), [(300,)])
        self.assertEqual(len(g.channel.sent), 1)

    async def test_early_force_serializes_new_writers_without_holding_sqlite(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 5)
        cut = T0 + timedelta(minutes=7)
        entered, release = asyncio.Event(), asyncio.Event()
        async def pause(*args, **kwargs):
            entered.set()
            await release.wait()
            return 1.0
        with patch('utils.reward_engine.resolve_earn_multiplier', pause):
            force = asyncio.create_task(mvp_engine.settle_cycle(FakeBot(g), g, now=cut, force=True))
            await asyncio.wait_for(entered.wait(), 3)
            writer = asyncio.create_task(mvp_engine.record_activity(G1, 2, now=cut, message_score=50))
            await self.x('UPDATE mvp_config SET enabled=1')  # unrelated writer still runs
            self.assertFalse(writer.done())
            release.set()
            done, written = await asyncio.gather(force, writer)
        self.assertTrue(written)
        self.assertEqual(done['cycle_end'], cut.isoformat())
        self.assertEqual(await self.board(cut), [(2, 50, 0, 50, 1)])
        self.assertEqual(await self.q('SELECT user_id FROM mvp_payouts'), [(1,)])

    async def test_announcement_failure_is_not_replayed_while_roles_repair(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1, 2], role_id=777)
        await self.score(G1, 1, 4)
        g.channel.send = AsyncMock(side_effect=TimeoutError())
        with patch.object(g.get_member(1), 'add_roles', side_effect=RuntimeError('failed')):
            await self.settle(g, T0 + timedelta(hours=5))
        g.get_member(2).roles.append(g.role)
        with patch.object(mvp_engine, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = T0 + timedelta(hours=6)
            await cogs.mvp.MVP.mvp_cycle_task.coro(SimpleNamespace(bot=FakeBot(g)))
        self.assertEqual(g.get_member(1).roles, [g.role])
        self.assertEqual(g.get_member(2).roles, [])
        self.assertEqual(await self.balance(G1, 1), 300)
        g.channel.send.assert_awaited_once()

    async def test_background_catchup_is_bounded_and_does_not_skip_populated_periods(self):
        await self.configure(G1, ranks=1, rewards=(1,), role=None)
        g = self.make_guild(G1, [1])
        for i in range(10):
            await self.score(G1, 1, 1, at=T0 + timedelta(hours=i*6))
        cog = SimpleNamespace(bot=FakeBot(g))
        with patch.object(mvp_engine, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = T0 + timedelta(hours=65)
            await cogs.mvp.MVP.mvp_cycle_task.coro(cog)
            self.assertEqual(await self.balance(G1, 1), 8)
            await cogs.mvp.MVP.mvp_cycle_task.coro(cog)
            self.assertEqual(await self.balance(G1, 1), 10)
        self.assertEqual(len(g.channel.sent), 10)
        ends = await self.q('SELECT cycle_end FROM mvp_history ORDER BY id')
        self.assertEqual(ends, sorted(set(ends)))

    async def test_active_ranks_match_payouts_for_fractional_ties(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2, 3])
        for uid, score in [(1, 1.000002), (2, 1.0000025), (3, 1)]:
            await self.score(G1, uid, score)
        self.assertEqual([(r[0], r[4]) for r in await self.board(T0)], [(1, 1), (2, 1), (3, 2)])
        with patch.object(prestige, 'get_prestige_earn_multiplier', return_value=1.5) as lookup:
            done = await self.settle(g, T0 + timedelta(hours=4))
        self.assertEqual([(w['user_id'], w['coins_credited']) for w in done['winners']], [(1, 450), (2, 450)])
        self.assertEqual([c.kwargs['member'].id for c in lookup.await_args_list], [1, 2])

    async def test_slow_rollover_preserves_first_score_beyond_captured_now_on_duration_change(self):
        await self.configure(G1, ranks=1, hours=24, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 7, at=T0 - timedelta(hours=6), hours=6)
        # The pass for 06–12 Cairo starts at 17:59. The next write arrives
        # at 18:00 while winner verification is still running.
        six_pm = T0 + timedelta(hours=4)
        async def delayed(*args, **kwargs):
            await self.score(G1, 2, 8, at=six_pm, hours=24)
            return 1.0
        with patch('utils.reward_engine.resolve_earn_multiplier', delayed):
            await self.settle(g, six_pm - timedelta(minutes=1))
        self.assertEqual(await self.board(six_pm), [(2, 8, 0, 8, 1)])
        # One pending empty interval, then the new duration applies.
        await self.settle(g, six_pm + timedelta(minutes=1))
        await self.settle(g, six_pm + timedelta(days=1))
        self.assertEqual(await self.q('SELECT user_id FROM mvp_payouts ORDER BY id'), [(1,), (2,)])

    async def test_shorter_duration_cannot_backdate_a_concurrent_score(self):
        await self.configure(G1, ranks=1, hours=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 7, at=T0 - timedelta(hours=6), hours=6)
        # This score arrives in the 12–18 bucket just after 13:00 Cairo.
        late = T0 - timedelta(hours=1) + timedelta(seconds=1)
        async def delayed(*args, **kwargs):
            await self.score(G1, 2, 8, at=late, hours=1)
            return 1.0
        with patch('utils.reward_engine.resolve_earn_multiplier', delayed):
            done = await self.settle(g, late - timedelta(seconds=2))
        self.assertGreater(datetime.fromisoformat(done['next_end']), late)
        self.assertEqual(await self.board(late), [(2, 8, 0, 8, 1)])
        await self.settle(g, T0 + timedelta(hours=4))
        self.assertEqual(await self.q('SELECT cycle_hours FROM mvp_cycle_state'), [(1,)])
        self.assertEqual(await self.q('SELECT user_id FROM mvp_payouts ORDER BY id'), [(1,), (2,)])

    async def test_force_command_reports_failed_payout_and_leaves_retryable_cycle(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1])
        cog = SimpleNamespace(bot=FakeBot(g))
        itx = SimpleNamespace(guild=g, response=AsyncMock(), followup=AsyncMock())
        await self.score(G1, 1, 2)
        with patch('utils.reward_engine.give_reward', return_value={'success': False, 'amount': 0}), \
             patch.object(mvp_engine, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = T0 + timedelta(minutes=1)
            await cogs.mvp.MVP.mvp_force.callback(cog, itx)
        self.assertIn('Could not confirm', itx.followup.send.await_args.args[0])
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        self.assertEqual(await self.q('SELECT last_settled_end FROM mvp_cycle_state'), [(None,)])
        await self.settle(g, T0 + timedelta(minutes=2), force=True)
        self.assertEqual(await self.balance(G1, 1), 300)

    async def test_setup_does_not_save_invalid_or_discord_owned_role(self):
        g = self.make_guild(G1, [1], role_id=777)
        g.premium_subscriber_role = g.role
        itx = SimpleNamespace(guild=g, response=AsyncMock())
        for args in ({'cycle_hours': 0}, {'cycle_hours': 169}, {'voice_weight': -1},
                     {'chat_weight': float('nan')}, {'mvp_role': g.role}):
            await cogs.mvp.MVP.mvp_setup.callback(SimpleNamespace(), itx, **args)
            self.assertTrue(itx.response.send_message.await_args.kwargs['ephemeral'])
            self.assertEqual(await self.q('SELECT * FROM mvp_config'), [])

    async def test_setup_partial_update_preserves_omitted_configuration(self):
        g = self.make_guild(G1, [1], role_id=777)
        channel = SimpleNamespace(id=888, mention='<#888>')
        await self.configure(G1, ranks=2, hours=12, role=777)
        await self.x('UPDATE mvp_config SET announce_channel_id=888, chat_word_weight=3, voice_minute_weight=4 WHERE guild_id=?', (G1,))
        itx = SimpleNamespace(guild=g, response=AsyncMock())

        # Set each option independently and assert every omitted value stays.
        for args, expected in (
            ({'chat_weight': 7.5}, (777, 888, 12, 7.5, 4.0)),
            ({'mvp_role': g.role}, (777, 888, 12, 7.5, 4.0)),
            ({'announce_channel': channel}, (777, 888, 12, 7.5, 4.0)),
            ({'cycle_hours': 9}, (777, 888, 9, 7.5, 4.0)),
            ({'voice_weight': 6.0}, (777, 888, 9, 7.5, 6.0)),
        ):
            await cogs.mvp.MVP.mvp_setup.callback(SimpleNamespace(), itx, **args)
            self.assertEqual(await self.q('SELECT mvp_role_id, announce_channel_id, cycle_hours, chat_word_weight, voice_minute_weight FROM mvp_config WHERE guild_id=?', (G1,)), [expected])

    async def test_unavailable_guild_is_not_a_winnerless_cycle(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1, 2], role_id=777)
        g.get_member(2).roles.append(g.role)
        await self.score(G1, 1, 4)
        g.unavailable = True
        when = T0 + timedelta(hours=5)
        self.assertIsNone(await self.settle(g, when))
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        self.assertEqual(await self.q('SELECT last_settled_end FROM mvp_cycle_state'), [(None,)])
        self.assertIn(g.role, g.get_member(2).roles)
        g.unavailable = False
        await self.settle(g, when)
        self.assertEqual([m.id for m in g.members if m.roles], [1])

    async def test_exclusive_award_reports_overlapping_features_without_erasing_their_records(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1, 2], role_id=777)
        g.get_member(2).roles.append(g.role)
        await self.x('INSERT INTO boost_config (guild_id, boost1_role_id) VALUES (?,777)', (G1,))
        await self.x('INSERT INTO prestige_roles (guild_id,tier,role_id) VALUES (?,2,777)', (G1,))
        await self.x("INSERT INTO shop_items (guild_id,name,price,type,role_id) VALUES (?,'Owned',5,'role',777)", (G1,))
        await self.x("INSERT INTO equipped_roles (guild_id,user_id,role_id,item_name) VALUES (?,2,777,'Owned')", (G1,))
        await self.x('INSERT INTO leveling_rewards (guild_id,level,role_id) VALUES (?,3,777)', (G1,))
        await self.x('INSERT INTO reaction_roles (guild_id,message_id,role_id) VALUES (?,888,777)', (G1,))
        tables = ('boost_config', 'shop_items', 'prestige_roles', 'equipped_roles',
                  'leveling_rewards', 'reaction_roles')
        before = [await self.q('SELECT * FROM ' + name) for name in tables]
        await self.score(G1, 1, 5)
        with contextlib.redirect_stdout(io.StringIO()) as log:
            await mvp_engine.settle_cycle(FakeBot(g), g, now=T0 + timedelta(hours=5))
            await mvp_roles.reconcile_mvp_role(g)
        self.assertEqual(log.getvalue().count('configuration conflict:'), 1, log.getvalue())
        for name in ('Booster', 'Prestige', 'Shop/equip', 'Level', 'Reaction roles'):
            self.assertIn(name, log.getvalue())
        self.assertEqual([m.id for m in g.members if m.roles], [1])
        self.assertEqual(before, [await self.q('SELECT * FROM ' + name) for name in tables])

    async def test_award_rechecked_after_slow_enumeration_before_role_write(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1], role_id=777)
        await self.score(G1, 1, 7)
        g.chunked = False
        async def slow_fetch(limit):
            yield g.get_member(1)
            await self.x('UPDATE mvp_config SET mvp_role_id=NULL')
        g.fetch_members = slow_fetch
        await self.settle(g, T0 + timedelta(hours=5))
        self.assertEqual(g.get_member(1).roles, [])
        self.assertEqual(await self.balance(G1, 1), 300)

    async def test_unknown_contender_defers_until_member_fetch_succeeds(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [2])
        for uid in (1, 2):
            await self.score(G1, uid, 10-uid)
        g.fetch_member = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await self.settle(g, T0+timedelta(hours=5))
        self.assertEqual(await self.q('SELECT last_settled_end FROM mvp_cycle_state'), [(None,)])
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        g.fetch_member = AsyncMock(return_value=FakeMember(g, 1, self.events))
        await self.settle(g, T0+timedelta(hours=5))
        self.assertEqual(await self.balance(G1, 1), 300)
        self.assertEqual(await self.balance(G1, 2), 0)

    async def test_role_repair_isolated_retry_then_winnerless_clears_without_replaying(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1, 2, 3, 4], role_id=777)
        for uid in (1, 2):
            await self.score(G1, uid, 5)
        for uid in (3, 4):
            g.get_member(uid).roles.append(g.role)  # manually given, no ownership row
        with patch.object(g.get_member(1), 'add_roles', side_effect=TimeoutError()), \
             patch.object(g.get_member(3), 'remove_roles', side_effect=PermissionError()):
            await self.settle(g, T0+timedelta(hours=5))
        self.assertEqual([m.id for m in g.members if g.role in m.roles], [2, 3])
        self.assertTrue(await mvp_roles.reconcile_mvp_role(g))
        self.assertEqual([m.id for m in g.members if g.role in m.roles], [1, 2])
        self.assertTrue(await mvp_roles.reconcile_mvp_role(g))
        self.assertEqual(len(self.events), 3)  # 2 adds, 1 announcement
        empty = await self.settle(g, T0+timedelta(hours=11))
        self.assertFalse(empty['winners'])
        self.assertFalse(any(m.roles for m in g.members))
        self.assertIsNone(await utils.timed_ownership.mvp_role_entitled(G1, 1, 777))
        self.assertEqual(len(await self.q('SELECT * FROM mvp_history')), 2)
        self.assertEqual(len(await self.q('SELECT * FROM mvp_payouts')), 2)
        self.assertEqual(len(g.channel.sent), 1)
        self.assertEqual(await self.q('SELECT last_settled_end FROM mvp_cycle_state'), [(empty['cycle_end'],)])

    async def test_incomplete_cache_reports_partial_until_full_fetch_finds_unknown_holder(self):
        await self.configure(G1)
        g = self.make_guild(G1, [1, 2], role_id=777)
        missing = g.members_by_id.pop(2)
        missing.roles.append(g.role)
        await self.score(G1, 1, 5)
        await self.settle(g, T0+timedelta(hours=5))
        self.assertIn(g.role, g.get_member(1).roles)
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        async def truncated(limit):
            yield g.get_member(1)
        g.fetch_members = truncated
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        async def complete(limit):
            self.assertIsNone(limit)
            yield g.get_member(1)
            yield missing
        g.fetch_members = complete
        self.assertTrue(await mvp_roles.reconcile_mvp_role(g))
        self.assertNotIn(g.role, missing.roles)

    async def test_legacy_award_and_permission_recovery_do_not_guess_old_winners(self):
        await self.configure(G1)
        g = self.make_guild(G1, [1, 2], role_id=777)
        await self.score(G1, 1, 5)
        start = (await self.q('SELECT cycle_start FROM mvp_cycle_state'))[0][0]
        await self.x("INSERT INTO mvp_history (guild_id,user_id,user_display_name,score,cycle_start,cycle_end) "
                     "VALUES (?,2,'past',50,'before','old')", (G1,))
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        await self.x("UPDATE mvp_history SET cycle_end=?", (start,))
        self.assertTrue(await mvp_roles.reconcile_mvp_role(g))
        self.assertIn(g.role, g.get_member(2).roles)
        g.role.managed = True
        await self.settle(g, T0+timedelta(hours=5))
        g.role.managed = False
        g.me.guild_permissions.manage_roles = False
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        g.me.guild_permissions.manage_roles = True
        g.role.position = 11
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        self.assertEqual([m.id for m in g.members if m.roles], [2])
        g.role.position = 1
        self.assertTrue(await mvp_roles.reconcile_mvp_role(g))
        self.assertEqual([m.id for m in g.members if m.roles], [1])
        self.assertEqual(len(g.channel.sent), 1)

    async def test_dispatched_voice_minute_keeps_observation_time_and_legacy_flags(self):
        await self.configure(G1, voice_w=4)
        g = self.make_guild(G1, [1, 2])
        g.afk_channel = None
        g.voice_channels = [SimpleNamespace(id=55, members=g.members)]
        for m in g.members:
            m.bot = False
            m.voice = SimpleNamespace(self_mute=False, mute=False, self_deaf=False, deaf=False)
        six = datetime(2026, 11, 18, 6, tzinfo=CAIRO_TZ).astimezone(timezone.utc)
        before = six - timedelta(seconds=1)
        entries = []
        gate = asyncio.Event()
        # Exercise discord.py's real event scheduling, without logging in.
        bot = cogs.mvp.commands.Bot(command_prefix='!', intents=discord.Intents.none())
        async with bot:
            async def capture(guild, member, flags):
                await gate.wait()
                entries.append((set(flags), activity_engine.voice_tick_at.get()))
                await cogs.mvp.MVP.on_activity_voice_tick(None, guild, member, flags)
            bot.add_listener(capture, 'on_activity_voice_tick')
            original = bot._schedule_event
            scheduled = []
            def track(*args, **kwargs):
                task = original(*args, **kwargs)
                scheduled.append(task)
                return task
            engine = SimpleNamespace(bot=SimpleNamespace(guilds=[g], dispatch=bot.dispatch))
            with patch.object(bot, '_schedule_event', track), \
                 patch.object(activity_engine, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = before
                await activity_engine.ActivityEngine.voice_tick_task.coro(engine)
            self.assertIsNone(activity_engine.voice_tick_at.get())
            self.assertIsNone(await self.settle(g, six))
            with patch.object(cogs.mvp, 'datetime', wraps=datetime) as later:
                later.now.return_value = six
                gate.set()
                await asyncio.gather(*scheduled)
        keys = {'self_mute', 'mute', 'self_deaf', 'deaf', 'channel_id'}
        self.assertEqual(entries, [(keys, before), (keys, before)])
        self.assertEqual(await self.board(before), [(1, 0, 1, 4, 1), (2, 0, 1, 4, 1)])
        self.assertEqual(await self.board(six), [])

    async def test_activity_listeners_and_existing_slash_only_show_active_cycle(self):
        await self.configure(G1, chat_w=2.5, voice_w=4)
        g = self.make_guild(G1, [1, 2])
        old, current = g.members
        old.bot = current.bot = False
        cog = SimpleNamespace(bot=FakeBot(g))
        cls = cogs.mvp.MVP
        for author, at in ((old, T0 - timedelta(hours=6)), (current, T0)):
            message = SimpleNamespace(author=author, guild=g, created_at=at)
            await cls.on_activity_message(cog, message, 5)
        with patch.object(cogs.mvp, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = T0
            await cls.on_activity_voice_tick(cog, g, current, {})
        self.assertEqual(await self.q("SELECT * FROM mvp_scores"), [])
        self.assertEqual(await self.board(T0), [(2, 12.5, 1, 16.5, 1)])
        interaction = SimpleNamespace(guild=g, response=SimpleNamespace(send_message=AsyncMock()))
        for delta in (0, 6):
            with patch.object(mvp_engine, 'datetime', wraps=datetime) as clock:
                clock.now.return_value = T0+timedelta(hours=delta)
                await cls.mvp_scores.callback(cog, interaction)
            sent = interaction.response.send_message.await_args
            if not delta:
                self.assertEqual([f.name for f in sent.kwargs['embed'].fields], ['🥇 user2'])
                self.assertIn('16.5 total', sent.kwargs['embed'].fields[0].value)
            else:
                self.assertIn('No scores', sent.args[0])

    # ── dashboard API validation ──
    def test_dashboard_validation_caps_ranks_and_rewards(self):
        from dashboard.api.mvp import _validated_mvp_numbers as v
        ok, err = v({"cycle_hours": 6, "winner_ranks": 10, "rank_rewards": [5] * 10,
                     "min_activity_words": 0})
        self.assertIsNone(err)
        self.assertEqual(len(ok["rewards"]), 10)
        for bad in ({"winner_ranks": 11}, {"winner_ranks": 0}, {"rank_rewards": [-1]},
                    {"min_activity_words": -3}, {"cycle_hours": 0}, {"chat_word_weight": -1}):
            payload = {"cycle_hours": 6, "winner_ranks": 3, "rank_rewards": [1, 2, 3]}
            payload.update(bad)
            self.assertIsNotNone(v(payload)[1], bad)

    async def test_default_config_preserves_single_winner_no_coin_behaviour(self):
        cfg = await mvp_engine.get_config(G1)                  # no row at all
        self.assertEqual((cfg["winner_ranks"], cfg["rank_rewards"], cfg["min_activity_words"]),
                         (1, [0], 0.0))

    async def test_partial_enumeration_keeps_known_holders_until_complete(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1, 2, 3], role_id=777)
        await self.score(G1, 1, 8)
        hidden = g.members_by_id.pop(3)
        holder = g.get_member(2)
        holder.roles.append(g.role)
        async def interrupted(limit):
            yield holder
            raise TimeoutError('truncated member list')
        g.fetch_members = interrupted
        await self.settle(g, T0+timedelta(hours=4))
        self.assertIn(g.role, g.get_member(1).roles)  # safe addition
        self.assertIn(g.role, holder.roles)
        async def short(limit):
            yield holder
        g.fetch_members = short
        self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        self.assertIn(g.role, holder.roles)
        g.members_by_id[3] = hidden
        self.assertTrue(await mvp_roles.reconcile_mvp_role(g))
        self.assertNotIn(g.role, holder.roles)
        self.assertEqual(len(g.channel.sent), 1)

    async def test_message_waiting_for_config_cannot_be_overtaken_by_settlement(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 1)
        end = T0+timedelta(hours=4)
        pending, resume = asyncio.Event(), asyncio.Event()
        async def delayed(gid):
            pending.set()
            await resume.wait()
            return await mvp_engine.get_config(gid)
        g.get_member(2).bot = False
        message = SimpleNamespace(guild=g, author=g.get_member(2), created_at=end-timedelta(milliseconds=1))
        with patch.object(cogs.mvp, 'get_mvp_config', delayed):
            task = asyncio.create_task(cogs.mvp.MVP.on_activity_message(None, message, 9))
            await asyncio.wait_for(pending.wait(), 3)
            try:
                early = await self.settle(g, end)
            finally:
                resume.set()
                await task
        self.assertIsNone(early)
        await self.settle(g, end)
        self.assertEqual(await self.q('SELECT user_id, score FROM mvp_history'), [(2, 9)])
        self.assertEqual(await self.board(end), [])

    async def test_writers_queued_while_payout_transaction_is_open(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2, 3])
        await self.score(G1, 1, 1)
        end = T0+timedelta(hours=4)
        entered, resume = asyncio.Event(), asyncio.Event()
        reward = utils.reward_engine.give_reward
        async def pause(*args, **kwargs):
            result = await reward(*args, **kwargs)
            entered.set()
            await resume.wait()
            return result
        with patch('utils.reward_engine.give_reward', pause):
            task = asyncio.create_task(mvp_engine.settle_cycle(FakeBot(g), g, now=end))
            await asyncio.wait_for(entered.wait(), 3)
            writers = [asyncio.create_task(mvp_engine.record_activity(G1, uid, message_score=uid,
                       now=end+timedelta(microseconds=uid-3))) for uid in (2, 3)]
            await asyncio.sleep(0)
            resume.set()
            done, *written = await asyncio.wait_for(asyncio.gather(task, *writers), 5)
        self.assertEqual(written, [True, True])
        self.assertIsNone(done)
        await self.settle(g, end)
        self.assertEqual(await self.q('SELECT user_id,coins_credited FROM mvp_payouts'), [(2, 300)])
        self.assertEqual(await self.balance(G1, 1), 0)
        self.assertEqual(await self.board(end), [(3, 3, 0, 3, 1)])
        self.assertEqual(len(g.channel.sent), 1)

    async def test_fractional_winner_not_recorded_as_zero_in_history(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1])
        await self.score(G1, 1, 0.75)
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.q('SELECT score FROM mvp_history'), [(0.75,)])

    async def test_recovery_does_not_grant_again_on_stale_gateway_absence(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1], role_id=777)
        await self.score(G1, 1, 10)
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(self.events, [('role', 1), ('announce',)])
        # REST already shows the successful grant; the restarted gateway
        # has not caught up. An inconclusive lookup must not trigger a PUT.
        fresh = self.make_guild(G1, [1], role_id=777)
        remote = FakeMember(fresh, 1, self.events)
        remote.roles.append(fresh.role)
        fresh.fetch_member = AsyncMock(return_value=remote)
        self.assertTrue(await mvp_roles.reconcile_mvp_role(fresh))
        self.assertEqual(self.events, [('role', 1), ('announce',)])
        fresh.fetch_member.side_effect = TimeoutError()
        self.assertFalse(await mvp_roles.reconcile_mvp_role(fresh))
        self.assertEqual(self.events, [('role', 1), ('announce',)])
        self.assertEqual(await self.q('SELECT coins_credited FROM mvp_payouts'), [(300,)])

    async def test_commit_survives_stop_before_first_role_call_and_never_reannounces(self):
        await self.configure(G1, ranks=1)
        guild = self.make_guild(G1, [1], role_id=777)
        await self.score(G1, 1, 3)
        end = T0+timedelta(hours=4)
        with patch.object(mvp_engine, 'reconcile_mvp_role', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.settle(guild, end)
        self.assertEqual(guild.get_member(1).roles, [])
        self.assertEqual(guild.channel.sent, [])
        fresh = self.make_guild(G1, [1], role_id=777)
        with patch.object(mvp_engine, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = end+timedelta(minutes=5)
            for _ in range(2):
                await cogs.mvp.MVP.mvp_cycle_task.coro(SimpleNamespace(bot=FakeBot(fresh)))
        self.assertEqual(fresh.get_member(1).roles, [fresh.role])
        self.assertEqual(fresh.channel.sent, [])
        self.assertEqual(await self.balance(G1, 1), 300)
        self.assertEqual(await self.q('SELECT user_id FROM mvp_history'), [(1,)])
        self.assertEqual(await self.q('SELECT coins_credited FROM mvp_payouts'), [(300,)])
        self.assertEqual(await self.q("SELECT amount FROM transaction_ledger WHERE source='mvp'"), [(300,)])
        self.assertEqual(await self.q('SELECT cycle_start, last_settled_end FROM mvp_cycle_state'),
                         [(end.isoformat(), end.isoformat())])

    async def test_actual_ledger_insert_abort_is_not_a_successful_payment(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1], role_id=777)
        await self.score(G1, 1, 3)
        await self.x("CREATE TRIGGER reject_mvp BEFORE INSERT ON transaction_ledger "
                     "WHEN NEW.source='mvp' BEGIN SELECT RAISE(ABORT,'ledger offline'); END")
        with self.assertRaises((RuntimeError, aiosqlite.IntegrityError)):
            await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.balance(G1, 1), 0)
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        self.assertEqual(await self.q('SELECT * FROM mvp_history'), [])
        self.assertEqual(await self.q('SELECT last_settled_end FROM mvp_cycle_state'), [(None,)])
        self.assertEqual(self.events, [])
        await self.x('DROP TRIGGER reject_mvp')
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.balance(G1, 1), 300)

    async def test_departure_while_verifying_multiplier_defers_stale_payout(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 20)
        await self.score(G1, 2, 10)
        async def leave(*args, **kwargs):
            g.members_by_id.pop(1)
            g.member_count -= 1
            return 1.0
        with patch('utils.reward_engine.resolve_earn_multiplier', leave):
            self.assertIsNone(await self.settle(g, T0+timedelta(hours=4)))
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.q('SELECT user_id FROM mvp_history'), [(2,)])

    async def test_config_changed_while_verifying_winner_retries_without_old_payment(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 20)
        await self.score(G1, 2, 10)
        async def change(*args, **kwargs):
            await self.configure(G1, ranks=2, role=None, rewards=(600,10), hours=3)
            return 1.0
        with patch('utils.reward_engine.resolve_earn_multiplier', change):
            self.assertIsNone(await self.settle(g, T0+timedelta(hours=4)))
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.q('SELECT user_id,coins_credited FROM mvp_payouts ORDER BY rank'),
                         [(1,600),(2,10)])
        self.assertEqual(await self.q('SELECT cycle_hours FROM mvp_cycle_state'), [(3,)])

    async def test_membership_count_change_while_waiting_on_award_blocks_removal(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1, 2], role_id=777)
        await self.score(G1, 1, 10)
        await self.settle(g, T0+timedelta(hours=4))
        holder = g.get_member(2)
        holder.roles.append(g.role)
        original = mvp_roles.current_award
        async def change(*args):
            result = await original(*args)
            if read.await_count == 2:
                g.member_count += 1
            return result
        with patch.object(mvp_roles, 'current_award', side_effect=change) as read:
            self.assertFalse(await mvp_roles.reconcile_mvp_role(g))
        self.assertIn(g.role, holder.roles)

    async def mixed_key(self, gid=G1, *, last='2026-11-18T16:04:00+00:00'):
        await self.configure(gid, ranks=1)
        start = (T0 + timedelta(minutes=5)).isoformat()
        await self.x('INSERT INTO mvp_cycle_state(guild_id,cycle_start,cycle_hours) VALUES (?,?,6)',
                     (gid, start))
        # Old writer stored only the total and last event, not a log. Even
        # the apparently earlier runner-up cannot be ranked in isolation.
        for uid, points, at in ((1, 101, last), (3, 40, start)):
            await self.x('INSERT INTO mvp_cycle_scores VALUES(?,?,?,?,0,?,?)',
                         (gid, start, uid, points, points, at))
        return start, T0 + timedelta(hours=4)

    async def test_legacy_aggregate_crossing_cutoff_cannot_be_backdated(self):
        # Test each way of closing the *same* contaminated interval, not
        # a force against the new, clean cursor opened by the first pass.
        for gid, force in ((G1, False), (G2, True)):
            g = self.make_guild(gid, [1, 2, 3], role_id=777)
            start, end = await self.mixed_key(gid)
            state = 'SELECT cycle_start,last_settled_end FROM mvp_cycle_state WHERE guild_id=?'
            old = 'SELECT * FROM mvp_cycle_scores WHERE guild_id=? AND cycle_start=? ORDER BY user_id'
            original = await self.q(old, (gid, start))
            self.assertIsNone(await self.settle(g, end-timedelta(seconds=1), force=force))
            self.assertEqual(await self.q(state, (gid,)), [(start, None)])
            await self.score(gid, 2, 3, at=end+timedelta(minutes=12))
            self.assertIsNone(await self.settle(g, end+timedelta(minutes=47), force=force))
            self.assertEqual(await self.q(state, (gid,)), [(end.isoformat(), None)])
            self.assertEqual(await self.q(old, (gid, start)), original)
            self.assertEqual(await self.q('SELECT total_score FROM mvp_cycle_scores WHERE guild_id=? '
                                          'ORDER BY user_id', (gid,)), [(101,), (3,), (40,)])
            async with aiosqlite.connect(self.db_path) as db:
                board = await mvp_engine.active_scores(db, gid, now=end+timedelta(minutes=47))
            self.assertEqual(board, [(2, 3, 0, 3, 1)])
            self.assertEqual(await self.q('SELECT key,value FROM guild_settings_kv WHERE guild_id=? ORDER BY key',
                                          (gid,)), [('mvp:initial-key', end.isoformat()),
                                                    ('mvp:legacy-hold:' + start, end.isoformat())])
            self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
            self.assertEqual(await self.q('SELECT * FROM mvp_history'), [])
            self.assertEqual(await self.q("SELECT 1 FROM transaction_ledger WHERE source='mvp'"), [])
            self.assertEqual(await self.balance(gid, 1), 0)
            self.assertEqual(self.events, [])

    async def test_legacy_hold_hidden_and_frozen_even_before_first_tick(self):
        start, end = await self.mixed_key()
        old = await self.q('SELECT * FROM mvp_cycle_scores')
        before = end - timedelta(microseconds=1)
        self.assertEqual(await self.board(before), [])
        async with aiosqlite.connect(self.db_path) as db:
            self.assertEqual(await mvp_engine.active_scores(db, G1, now=before, count_only=True), 0)
        for uid in (1, 2, 3):
            self.assertFalse(await mvp_engine.record_activity(G1, uid, message_score=77, now=before))
        self.assertEqual(await self.q('SELECT * FROM mvp_cycle_scores'), old)
        self.assertEqual(await self.q('SELECT cycle_start FROM mvp_cycle_state'), [(start,)])
        self.assertTrue(await mvp_engine.record_activity(G1, 1, voice_score=2, voice_minutes=1, now=end))
        self.assertEqual(await self.board(end), [(1, 0, 1, 2, 1)])

    async def test_legacy_hold_crash_retry_previous_award_and_new_winner(self):
        g = self.make_guild(G1, [1, 2, 3, 4], role_id=777)
        start, end = await self.mixed_key()
        g.get_member(4).roles.append(g.role)
        await self.x("INSERT INTO mvp_history(guild_id,user_id,user_display_name,score,cycle_start,cycle_end) "
                     "VALUES (?,4,'previous',8,'earlier',?)", (G1, start))
        await self.score(G1, 1, 1, at=end)
        await self.score(G1, 2, 8, at=end+timedelta(hours=1))
        await self.x("CREATE TRIGGER abort_move BEFORE UPDATE ON mvp_cycle_state "
                     "BEGIN SELECT RAISE(ABORT,'stop before cursor'); END")
        with self.assertRaisesRegex(aiosqlite.IntegrityError, 'stop before cursor'):
            await self.settle(g, end)
        self.assertEqual(await self.q('SELECT cycle_start,last_settled_end FROM mvp_cycle_state'), [(start, None)])
        self.assertEqual(await self.q('SELECT * FROM guild_settings_kv WHERE guild_id=?', (G1,)), [])
        await self.x('DROP TRIGGER abort_move')
        self.assertEqual(await asyncio.gather(self.settle(g, end), self.settle(g, end, force=True)), [None, None])
        await database.init_db()
        async with aiosqlite.connect(self.db_path) as db:
            self.assertEqual(await mvp_roles.current_award(db, G1), (777, start, {4}))
        self.assertEqual(await self.q('SELECT key FROM guild_settings_kv WHERE guild_id=?', (G1,)),
                         [('mvp:legacy-hold:' + start,)])
        self.assertEqual(await self.q('SELECT * FROM mvp_payouts'), [])
        self.assertEqual(self.events, [])
        next_end = end + timedelta(hours=6)
        done = await self.settle(g, next_end)
        self.assertEqual((done['cycle_start'], done['cycle_end']), (end.isoformat(), next_end.isoformat()))
        await database.init_db()
        self.assertIsNone(await self.settle(g, next_end, force=True))
        await mvp_roles.reconcile_mvp_role(g)
        self.assertEqual(await self.q('SELECT user_id,score FROM mvp_history ORDER BY id'), [(4, 8), (2, 8)])
        self.assertEqual(await self.q('SELECT user_id,coins_credited FROM mvp_payouts'), [(2, 300)])
        self.assertEqual(await self.q("SELECT amount FROM transaction_ledger WHERE source='mvp'"), [(300,)])
        self.assertEqual(await self.balance(G1, 1), 0)
        self.assertEqual(await self.balance(G1, 2), 300)
        self.assertEqual(self.events, [('role', 2), ('announce',)])
        self.assertEqual(g.get_member(4).roles, [])

    async def test_legacy_hold_drains_clean_backlog_and_survives_duration_change(self):
        g = self.make_guild(G1, [1, 2, 3], role_id=777)
        start, end = await self.mixed_key(last='2026-11-18T16:00:00+00:00')
        await self.x('UPDATE mvp_cycle_state SET last_settled_end=?', (T0.isoformat(),))
        await self.configure(G1, hours=3, ranks=1)
        for uid, delta in ((2, 1), (1, 12), (3, 26)):
            await self.score(G1, uid, uid, at=end+timedelta(hours=delta), hours=3)
        late = end + timedelta(hours=26, minutes=47)
        self.assertIsNone(await self.settle(g, late, force=True))
        self.assertEqual(await self.q('SELECT * FROM mvp_cycle_state'), [(G1, end.isoformat(), 6, T0.isoformat())])
        first, second = [await self.settle(g, late) for _ in range(2)]
        self.assertEqual([s['cycle_end'] for s in (first, second)],
                         [(end+timedelta(hours=h)).isoformat() for h in (6, 18)])
        self.assertEqual(await self.board(late), [(3, 3, 0, 3, 1)])
        self.assertEqual(await self.q('SELECT cycle_hours FROM mvp_cycle_state'), [(3,)])
        third = await self.settle(g, late, force=True)
        self.assertEqual(third['next_end'], (end+timedelta(hours=27)).isoformat())
        self.assertEqual(await self.q('SELECT user_id,score FROM mvp_history ORDER BY id'), [(2, 2), (1, 1), (3, 3)])
        self.assertEqual(await self.q('SELECT total_score FROM mvp_cycle_scores WHERE cycle_start=? ORDER BY user_id',
                                      (start,)), [(101,), (40,)])

    async def test_legacy_hold_even_when_old_upsert_hid_the_late_timestamp(self):
        # HEAD did `last_activity_at = excluded.last_activity_at`, not MAX.
        # A delayed older write could hide a post-cut event. Even an aligned
        # start and a plausible final timestamp do not prove provenance.
        for gid, force in ((G1, False), (G2, True)):
            g = self.make_guild(gid, [1, 2, 3], role_id=777)
            await self.configure(gid, ranks=1)
            start, end = mvp_engine.cycle_bounds(T0, 6)
            if not force:
                start = T0
            await self.x('INSERT INTO mvp_cycle_state VALUES (?,?,6,NULL)', (gid, start.isoformat()))
            before = end - timedelta(microseconds=1)
            for at, uid, amount in ((start, 1, 1), (T0, 2, 40),
                                    (end+timedelta(microseconds=1), 1, 100), (before, 1, 1)):
                await self.x('''INSERT INTO mvp_cycle_scores VALUES (?,?,?,?,0,?,?)
                    ON CONFLICT(guild_id,cycle_start,user_id) DO UPDATE SET
                    message_score=message_score+excluded.message_score,
                    total_score=total_score+excluded.total_score, last_activity_at=excluded.last_activity_at''',
                             (gid, start.isoformat(), uid, amount, amount, at.isoformat()))
            source = 'SELECT * FROM mvp_cycle_scores WHERE guild_id=? AND cycle_start=? ORDER BY user_id'
            original = await self.q(source, (gid, start.isoformat()))
            self.assertEqual(original[0][-2:], (102, before.isoformat()))
            async with aiosqlite.connect(self.db_path) as db:
                self.assertEqual(await mvp_engine.active_scores(db, gid, now=before), [])
            self.assertFalse(await mvp_engine.record_activity(gid, 1, message_score=9, now=before))
            self.assertIsNone(await self.settle(g, end, force=force))
            self.assertEqual(await self.q('SELECT cycle_start,last_settled_end FROM mvp_cycle_state '
                                          'WHERE guild_id=?', (gid,)), [(end.isoformat(), None)])
            self.assertEqual(await self.q('SELECT * FROM mvp_payouts WHERE guild_id=?', (gid,)), [])
            self.assertEqual(await self.q('SELECT * FROM mvp_history WHERE guild_id=?', (gid,)), [])
            self.assertEqual(await self.balance(gid, 1), 0)
            self.assertEqual(await self.q(source, (gid, start.isoformat())), original)
        self.assertEqual(self.events, [])

    async def test_first_clean_key_is_proven_only_by_committed_writes(self):
        g = self.make_guild(G1, [1, 2], role_id=777)
        await self.configure(G1, ranks=1)
        await self.x("CREATE TRIGGER stop_score BEFORE INSERT ON mvp_cycle_scores "
                     "BEGIN SELECT RAISE(ABORT,'stop first score'); END")
        with self.assertRaisesRegex(aiosqlite.IntegrityError, 'stop first score'):
            await self.score(G1, 1, 90)
        self.assertEqual(await self.q('SELECT * FROM mvp_cycle_state'), [])
        self.assertEqual(await self.q('SELECT * FROM guild_settings_kv WHERE guild_id=?', (G1,)), [])
        await self.x('DROP TRIGGER stop_score')
        await self.score(G1, 2, 40)
        await self.score(G1, 1, 1)
        await database.init_db()
        self.assertEqual([r[3] for r in await self.board(T0)], [40, 1])
        self.assertEqual(await self.q('SELECT key,value FROM guild_settings_kv WHERE guild_id=?', (G1,)),
                         [('mvp:initial-key', mvp_engine.cycle_bounds(T0, 6)[0].isoformat())])
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.q('SELECT user_id,score FROM mvp_history'), [(2, 40)])
        self.assertEqual(await self.balance(G1, 2), 300)

    async def test_legacy_hold_unknown_timestamps_never_pay_or_block_other_guilds(self):
        g = self.make_guild(G1, [1, 3])
        start, end = await self.mixed_key(last=None)
        for bad in (None, 'invalid', (T0 - timedelta(days=1)).isoformat()):
            await self.x('UPDATE mvp_cycle_scores SET last_activity_at=? WHERE user_id=1', (bad,))
            self.assertEqual(await self.board(T0+timedelta(hours=1)), [])
            self.assertIsNone(await self.settle(g, end-timedelta(seconds=1), force=True))
        self.assertIsNone(await self.settle(g, end))
        self.assertEqual(await self.q('SELECT cycle_start FROM mvp_cycle_state'), [(end.isoformat(),)])
        # A regressed cursor and a seemingly usable timestamp cannot turn a
        # durable hold back into a payable period.
        await self.x('UPDATE mvp_cycle_state SET cycle_start=?', (start,))
        await self.x('UPDATE mvp_cycle_scores SET last_activity_at=?', (start,))
        self.assertEqual(await self.board(T0+timedelta(hours=1)), [])
        self.assertIsNone(await self.settle(g, end, force=True))
        await self.configure(G2, ranks=1, role=None)
        await self.score(G2, 1, 9)
        await self.settle(self.make_guild(G2, [1]), end)
        self.assertEqual(await self.q('SELECT guild_id,user_id FROM mvp_payouts'), [(G2, 1)])

    async def test_early_force_overlap_is_not_a_legacy_hold(self):
        await self.configure(G1, ranks=1, role=None)
        g = self.make_guild(G1, [1, 2])
        await self.score(G1, 1, 3)
        cut = T0 + timedelta(minutes=7)
        await self.score(G1, 2, 6, at=cut)
        self.assertIsNone(await self.settle(g, cut, force=True))
        self.assertEqual(await self.q('SELECT key,value FROM guild_settings_kv WHERE guild_id=?', (G1,)),
                         [('mvp:initial-key', mvp_engine.cycle_bounds(T0, 6)[0].isoformat())])
        self.assertEqual([r[0] for r in await self.board(cut)], [2, 1])
        await self.settle(g, T0+timedelta(hours=4))
        self.assertEqual(await self.q('SELECT user_id FROM mvp_payouts'), [(2,)])

    async def test_inconsistent_existing_payout_cannot_pay_same_end_under_new_rank(self):
        await self.configure(G1, ranks=1)
        g = self.make_guild(G1, [1], role_id=777)
        await self.score(G1, 1, 9)
        end = T0+timedelta(hours=4)
        await self.x('INSERT INTO mvp_payouts(guild_id,cycle_end,user_id,rank,coins_credited) '
                     'VALUES(?,?,1,2,200)', (G1, end.isoformat()))
        with self.assertRaisesRegex(RuntimeError, 'already recorded'):
            await self.settle(g, end)
        self.assertEqual(await self.balance(G1, 1), 0)
        self.assertEqual(await self.q('SELECT rank FROM mvp_payouts'), [(2,)])
        self.assertEqual(await self.q('SELECT * FROM mvp_history'), [])
        self.assertEqual(self.events, [])


if __name__ == "__main__":
    unittest.main()
