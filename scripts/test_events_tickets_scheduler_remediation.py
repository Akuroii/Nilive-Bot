"""Ticket, event-race and scheduler reliability/security regressions.

Run: python scripts/test_events_tickets_scheduler_remediation.py
All state is temporary; Discord clients/channels are mocked.
"""
import asyncio
import os
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-events-scheduler-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "runtime.db")
os.environ["OWNER_ID"] = "999"

import aiosqlite
import database
import cogs.events as events_mod
import cogs.scheduler as scheduler_mod
import cogs.tickets as tickets_mod

GUILD, CHANNEL = 10, 100


class RuntimeRemediationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(database.init_db())

    async def asyncSetUp(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            for table in ("event_winners", "events", "tickets", "scheduled_messages"):
                await db.execute(f"DELETE FROM {table}")
            await db.commit()

    async def test_deleted_staff_role_fails_closed_for_ticket_claim(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute(
                "INSERT INTO tickets(guild_id,channel_id,user_id,staff_role_id,status) VALUES (?,?,?,?, 'open')",
                (GUILD, CHANNEL, 200, 999))
            await db.commit()
        response = SimpleNamespace(send_message=AsyncMock())
        user = SimpleNamespace(id=300, display_name="Member", roles=[],
                               guild_permissions=SimpleNamespace(manage_channels=False))
        interaction = SimpleNamespace(
            channel=SimpleNamespace(id=CHANNEL, edit=AsyncMock()),
            guild=SimpleNamespace(id=GUILD, get_role=lambda _rid: None),
            user=user, response=response)
        view = tickets_mod.TicketControlView()
        button = next(item for item in view.children if item.custom_id == "ticket_claim")
        await button.callback(interaction)
        response.send_message.assert_awaited_once()
        self.assertIn("Only staff", response.send_message.await_args.args[0])
        async with aiosqlite.connect(database.DB_PATH) as db:
            claimed = await (await db.execute("SELECT claimed_by FROM tickets WHERE channel_id=?", (CHANNEL,))).fetchone()
        self.assertIsNone(claimed[0])
        interaction.channel.edit.assert_not_awaited()

    async def test_event_capacity_and_duplicate_checks_are_atomic_across_views(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO events(id,guild_id,title,type,reward_type,reward_value,max_winners) VALUES (1,?,'Race','button_race','coins','5',1)", (GUILD,))
            await db.commit()

        def interaction(user_id):
            return SimpleNamespace(
                user=SimpleNamespace(id=user_id, display_name=f"U{user_id}", mention=f"<@{user_id}>"),
                guild=SimpleNamespace(id=GUILD), client=object(),
                message=SimpleNamespace(edit=AsyncMock()),
                channel=SimpleNamespace(send=AsyncMock()),
                response=SimpleNamespace(send_message=AsyncMock()))

        first_view = events_mod.ButtonRaceView(1, 1, "coins", "5")
        second_view = events_mod.ButtonRaceView(1, 1, "coins", "5")
        first_i, second_i = interaction(200), interaction(300)
        with patch.object(events_mod, "get_currency_config", new=AsyncMock(return_value={
                 "coins": {"name": "Coins", "emoji": "C"},
                 "diamonds": {"name": "Gems", "emoji": "D"}})):
            await asyncio.gather(
                first_view.children[0].callback(first_i),
                second_view.children[0].callback(second_i))
        async with aiosqlite.connect(database.DB_PATH) as db:
            rows = await (await db.execute("SELECT user_id FROM event_winners WHERE event_id=1")).fetchall()
            balance = await (await db.execute(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, rows[0][0]))).fetchone()
            debts = await (await db.execute(
                "SELECT status FROM pending_rewards WHERE guild_id=? AND user_id=?",
                (GUILD, rows[0][0]))).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(balance[0], 5)
        self.assertEqual(debts, [("delivered",)])

        # A separate view/process retry by the same winner is rejected and
        # cannot pay again.
        retry_view = events_mod.ButtonRaceView(1, 2, "coins", "5")
        retry_i = interaction(rows[0][0])
        await retry_view.children[0].callback(retry_i)
        self.assertIn("already claimed", retry_i.response.send_message.await_args.args[0])
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual(await (await db.execute(
                "SELECT balance FROM economy WHERE guild_id=? AND user_id=?",
                (GUILD, rows[0][0]))).fetchone(), (5,))

    async def test_item_winner_receives_durable_item_reward_and_success_message(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO events(id,guild_id,title,type,reward_type,reward_value,max_winners) VALUES (1,?,'Race','button_race','item','Event Trophy',1)", (GUILD,))
            await db.commit()
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=200, display_name="Winner", mention="<@200>"),
            guild=SimpleNamespace(id=GUILD), client=object(),
            message=SimpleNamespace(edit=AsyncMock()),
            channel=SimpleNamespace(send=AsyncMock()),
            response=SimpleNamespace(send_message=AsyncMock()))
        view = events_mod.ButtonRaceView(1, 1, "item", "Event Trophy")
        await view.children[0].callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertIn("You won", interaction.response.send_message.await_args.args[0])
        self.assertIn("Event Trophy", interaction.response.send_message.await_args.args[0])
        async with aiosqlite.connect(database.DB_PATH) as db:
            debt = await (await db.execute("SELECT status FROM pending_rewards WHERE guild_id=? AND user_id=?", (GUILD, 200))).fetchone()
            item = await (await db.execute("SELECT item_name FROM inventory_items WHERE guild_id=? AND user_id=?", (GUILD, 200))).fetchone()
        self.assertEqual(debt, ("delivered",))
        self.assertEqual(item, ("Event Trophy",))

    async def test_scheduled_event_is_disabled_only_after_verified_launch(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("""
                INSERT INTO events(id,guild_id,title,description,type,reward_type,reward_value,
                                   max_winners,channel_id,schedule_type,schedule_time,enabled)
                VALUES (1,?,'Scheduled','Desc','button_race','coins','5',1,?,'scheduled',?,1)
            """, (GUILD, CHANNEL, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()))
            await db.commit()
        cog = object.__new__(events_mod.Events)
        channel = SimpleNamespace(send=AsyncMock())
        cog.bot = SimpleNamespace(get_guild=lambda _gid: SimpleNamespace(get_channel=lambda _cid: channel))
        cog._launch_event = AsyncMock(return_value=False)
        await events_mod.Events.scheduled_events_task.coro(cog)
        async with aiosqlite.connect(database.DB_PATH) as db:
            enabled = await (await db.execute("SELECT enabled FROM events WHERE id=1")).fetchone()
        self.assertEqual(enabled[0], 1)
        cog._launch_event = AsyncMock(return_value=True)
        await events_mod.Events.scheduled_events_task.coro(cog)
        async with aiosqlite.connect(database.DB_PATH) as db:
            enabled = await (await db.execute("SELECT enabled FROM events WHERE id=1")).fetchone()
        self.assertEqual(enabled[0], 0)

    async def test_scheduled_message_lease_is_exclusive_and_recovers_after_crash(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("""
                INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by)
                VALUES (1,?,?,'@everyone',?,'none',1,999)
            """, (GUILD, CHANNEL, past))
            await db.commit()
        cog = object.__new__(scheduler_mod.Scheduler)
        claims = await asyncio.gather(*(cog._claim_due(1) for _ in range(5)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)
        # A live lease excludes every other worker. After its expiry, a new
        # process recovers the unconsumed one-shot occurrence.
        self.assertIsNone(await cog._claim_due(1))
        async with aiosqlite.connect(database.DB_PATH) as db:
            raw = await (await db.execute("SELECT last_sent FROM scheduled_messages WHERE id=1")).fetchone()
            lease = json.loads(raw[0])
            lease["started_at"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
            await db.execute("UPDATE scheduled_messages SET last_sent=? WHERE id=1", (json.dumps(lease),))
            await db.commit()
        self.assertIsNone(await cog._claim_due(1))
        self.assertIsNotNone(await cog._claim_due(1))

    async def test_known_scheduled_send_failure_restores_due_row(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("""
                INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by)
                VALUES (1,?,?,'hello',?,'none',1,999)
            """, (GUILD, CHANNEL, past))
            await db.commit()
        cog = object.__new__(scheduler_mod.Scheduler)
        cog.bot = SimpleNamespace(get_channel=lambda _cid: None)
        claimed = await cog._claim_due(1)
        self.assertIsNotNone(claimed)
        self.assertEqual(await cog._fire(1, CHANNEL, "hello", None), "failed")
        await cog._restore_after_failure(claimed)
        self.assertIsNotNone(await cog._claim_due(1))

    async def test_cancellation_wins_over_inflight_failure_recovery(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute(
                "INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by) "
                "VALUES (1,?,?,'hello',?,'none',1,999)", (GUILD, CHANNEL, past))
            await db.commit()
        cog = object.__new__(scheduler_mod.Scheduler)
        claimed = await cog._claim_due(1)
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("UPDATE scheduled_messages SET enabled=0 WHERE id=1")
            await db.commit()
        await cog._restore_after_failure(claimed)
        self.assertIsNone(await cog._claim_due(1))
        async with aiosqlite.connect(database.DB_PATH) as db:
            row = await (await db.execute("SELECT enabled,send_at FROM scheduled_messages WHERE id=1")).fetchone()
        self.assertEqual(row, (0, past))

    async def test_scheduled_send_suppresses_all_mentions(self):
        channel = SimpleNamespace(send=AsyncMock())
        cog = object.__new__(scheduler_mod.Scheduler)
        cog.bot = SimpleNamespace(get_channel=lambda _cid: channel)
        self.assertEqual(await cog._fire(1, CHANNEL, "@everyone <@&123>", None), "sent")
        mentions = channel.send.await_args.kwargs["allowed_mentions"]
        self.assertFalse(mentions.everyone)
        self.assertFalse(mentions.users)
        self.assertFalse(mentions.roles)

    async def test_malformed_scheduled_embed_fails_without_sending_text_only(self):
        channel = SimpleNamespace(send=AsyncMock())
        cog = object.__new__(scheduler_mod.Scheduler)
        cog.bot = SimpleNamespace(get_channel=lambda _cid: channel)
        self.assertEqual(await cog._fire(1, CHANNEL, "hello", "{bad json"), "failed")
        channel.send.assert_not_awaited()

    async def test_ambiguous_send_timeout_keeps_at_most_once_claim(self):
        channel = SimpleNamespace(send=AsyncMock(side_effect=TimeoutError("ambiguous")))
        cog = object.__new__(scheduler_mod.Scheduler)
        cog.bot = SimpleNamespace(get_channel=lambda _cid: channel)
        self.assertEqual(await cog._fire(1, CHANNEL, "hello", None), "uncertain")

    async def test_repeat_overflow_is_bounded_and_invalid_row_does_not_stop_other_tasks(self):
        now = datetime.now(timezone.utc)
        for value in (10**20, scheduler_mod.MAX_REPEAT_INTERVALS["hourly"] + 1):
            with self.assertRaises(ValueError):
                scheduler_mod.compute_next_send(now, "hourly", value)
        past = (now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("""
                INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by)
                VALUES (1,?,?,'bad',?,'hourly',?,999)
            """, (GUILD, CHANNEL, past, scheduler_mod.MAX_REPEAT_INTERVALS["hourly"] + 1))
            await db.execute("""
                INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by)
                VALUES (2,?,?,'good',?,'none',1,999)
            """, (GUILD, CHANNEL, past))
            await db.commit()
        channel = SimpleNamespace(send=AsyncMock())
        cog = object.__new__(scheduler_mod.Scheduler)
        cog.bot = SimpleNamespace(get_channel=lambda _cid: channel)
        with patch("utils.level_ops.drain_xp_grants_sweep", new=AsyncMock(return_value={})), \
             patch("utils.pending_rewards.retry", new=AsyncMock(return_value={})), \
             patch("utils.streak_notifications.dispatch_streak_break_notifications", new=AsyncMock(return_value={})):
            await scheduler_mod.Scheduler.check_scheduled.coro(cog)
        channel.send.assert_awaited_once()
        self.assertEqual(channel.send.await_args.kwargs["content"], "good")


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
