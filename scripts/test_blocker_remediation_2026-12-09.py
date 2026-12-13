"""Focused reproductions for the eight pre-merge blockers (temporary DB only)."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-blockers-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "runtime.db")
os.environ["OWNER_ID"] = "999"
os.environ["SECRET_KEY"] = "test-only-not-a-credential"

import aiosqlite
import database
import utils.permissions as permissions
import utils.trade_engine as trade_engine
import utils.ledger as ledger
import utils.pending_rewards as pending
import cogs.events as events_mod
import cogs.tickets as tickets_mod
import cogs.scheduler as scheduler_mod
import cogs.moderation as moderation_mod
from utils.backup_restore import restore_sqlite_database, verify_sqlite_database

GUILD, A, B, STAFF = 10, 100, 200, 300


class HashableNamespace(SimpleNamespace):
    __hash__ = object.__hash__


class BlockerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(database.init_db())
        asyncio.run(trade_engine.ensure_trade_table())

    async def asyncSetUp(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            for table in ("transaction_ledger", "economy", "inventory_items",
                          "inventory_activity", "trade_history", "pending_rewards",
                          "event_winners", "events", "tickets", "ticket_settings", "ticket_categories",
                          "scheduled_messages", "dashboard_users", "bot_guilds"):
                try:
                    await db.execute(f"DELETE FROM {table}")
                except aiosqlite.Error:
                    pass
            await db.execute("INSERT INTO bot_guilds(guild_id,name,owner_id,synced_at) VALUES (?,?,?,?)",
                             (GUILD, "Test", B, datetime.now(timezone.utc).isoformat()))
            await db.execute("INSERT INTO ticket_settings(guild_id,support_role_id,max_per_user,name_format) VALUES (?,?,1,'ticket-{number}')", (GUILD, 900))
            await db.commit()

    async def wallet(self, user, balance=100, diamonds=10):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO economy(guild_id,user_id,balance,diamonds) VALUES (?,?,?,?)",
                             (GUILD, user, balance, diamonds))
            await db.commit()

    async def balances(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            return await (await db.execute("SELECT user_id,balance,diamonds FROM economy ORDER BY user_id")).fetchall()

    async def test_stale_synced_owner_cannot_moderate_but_manual_and_trusted_can(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO dashboard_users(guild_id,user_id,permission_level,added_by_name,enabled) VALUES (?,?,'owner','guild-owner-sync',1)", (GUILD, A))
            await db.execute("INSERT INTO dashboard_users(guild_id,user_id,permission_level,added_by_name,enabled) VALUES (?,?,'owner','manual',1)", (GUILD, STAFF))
            await db.commit()
        actor = SimpleNamespace(id=A, guild=SimpleNamespace(owner_id=B), top_role=SimpleNamespace(position=1, name="Low"))
        target = SimpleNamespace(guild=actor.guild, top_role=SimpleNamespace(position=10, name="High"))
        allowed, message = await permissions.can_moderate(actor, target, GUILD)
        self.assertFalse(allowed, message)
        actor.id = STAFF
        self.assertTrue((await permissions.can_moderate(actor, target, GUILD))[0])
        # Bot-wide trusted owners hold a sync-provenance row in every guild (add_guild_owner
        # with revoke_previous=False) and must keep it even though they are not the guild owner.
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO dashboard_users(guild_id,user_id,permission_level,added_by_name,enabled) VALUES (?,?,'owner','guild-owner-sync',1)", (GUILD, 999))
            await db.commit()
        actor.id = 999
        self.assertTrue((await permissions.can_moderate(actor, target, GUILD))[0])

    async def test_actual_moderation_callbacks_reject_stale_owner_and_allow_manual_owner(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO dashboard_users(guild_id,user_id,permission_level,added_by_name,enabled) VALUES (?,?,'owner','guild-owner-sync',1)", (GUILD, A))
            await db.commit()
        actor = HashableNamespace(id=A, display_name="Former owner", username="former",
                                  avatar_url=None, mention="<@100>",
                                  guild=HashableNamespace(id=GUILD, owner_id=B),
                                  top_role=HashableNamespace(position=1, name="Low"))
        target = HashableNamespace(id=400, display_name="Target", username="target",
                                   avatar_url=None, mention="<@400>", guild=actor.guild,
                                   top_role=HashableNamespace(position=10, name="High"),
                                   kick=AsyncMock(), ban=AsyncMock(), timeout=AsyncMock())
        interaction = HashableNamespace(user=actor, guild=actor.guild,
                                        response=SimpleNamespace(send_message=AsyncMock()))
        cog = object.__new__(moderation_mod.Moderation)
        for name in ("kick", "ban", "timeout", "warn"):
            callback = getattr(moderation_mod.Moderation, name).callback
            kwargs = {"member": target, "reason": "probe"}
            await callback(cog, interaction, **kwargs)
        target.kick.assert_not_awaited()
        target.ban.assert_not_awaited()
        target.timeout.assert_not_awaited()
        self.assertEqual(interaction.response.send_message.await_count, 4)
        # A legitimate manual owner delegation still bypasses role hierarchy.
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("UPDATE dashboard_users SET added_by_name='manual' WHERE user_id=?", (A,))
            await db.commit()
        await moderation_mod.Moderation.kick.callback(cog, interaction, target, "probe")
        target.kick.assert_awaited_once_with(reason="probe")

    async def test_trade_ledger_failure_rolls_back_every_leg_and_history(self):
        await self.wallet(A)
        await self.wallet(B)
        before = await self.balances()
        with patch("utils.ledger.log_transaction", new=AsyncMock(side_effect=RuntimeError("forced ledger failure"))):
            with self.assertRaisesRegex(RuntimeError, "forced ledger failure"):
                await trade_engine.execute_trade(GUILD, A, {"coins": 40, "diamonds": 3, "items": {}},
                                                 B, {"coins": 5, "diamonds": 1, "items": {}})
        self.assertEqual(await self.balances(), before)
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM trade_history")).fetchone())[0], 0)
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM transaction_ledger")).fetchone())[0], 0)

    async def test_trade_item_or_party_failure_rolls_back_currency_items_and_ledger(self):
        await self.wallet(A)
        await self.wallet(B)
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO inventory_items(guild_id,user_id,item_name,item_type,quantity,source) VALUES (?,?,'Sword','item',2,'test')", (GUILD, A))
            await db.commit()
        with patch.object(trade_engine, "_move_items", new=AsyncMock(side_effect=RuntimeError("party failure"))):
            with self.assertRaisesRegex(RuntimeError, "party failure"):
                await trade_engine.execute_trade(GUILD, A, {"coins": 40, "items": {"Sword": 1}},
                                                 B, {"diamonds": 2, "items": {}})
        self.assertEqual(await self.balances(), [(A, 100, 10), (B, 100, 10)])
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=?", (GUILD, A))).fetchone())[0], 2)
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM trade_history")).fetchone())[0], 0)
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM transaction_ledger")).fetchone())[0], 0)

    async def test_item_only_trade_idempotency_uses_durable_activity_identity(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO inventory_items(guild_id,user_id,item_name,item_type,quantity,source) VALUES (?,?,'Sword','item',2,'test')", (GUILD, A))
            await db.execute("INSERT INTO inventory_items(guild_id,user_id,item_name,item_type,quantity,source) VALUES (?,?,'Shield','item',2,'test')", (GUILD, B))
            await db.commit()
        first = await trade_engine.execute_trade(GUILD, A, {"items": {"Sword": 1}}, B, {"items": {"Shield": 1}}, idempotency_key="items")
        second = await trade_engine.execute_trade(GUILD, A, {"items": {"Sword": 1}}, B, {"items": {"Shield": 1}}, idempotency_key="items")
        self.assertEqual(first["trade_id"], second["trade_id"])
        self.assertTrue(second["duplicate"])
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM trade_history")).fetchone())[0], 1)
            self.assertEqual((await (await db.execute("SELECT quantity FROM inventory_items WHERE guild_id=? AND user_id=? AND item_name='Sword'", (GUILD, A))).fetchone())[0], 1)

    async def test_trade_is_idempotent_and_transfer_reversal_still_balances(self):
        await self.wallet(A)
        await self.wallet(B)
        offer_a = {"coins": 40, "diamonds": 3, "items": {}}
        offer_b = {"coins": 5, "diamonds": 1, "items": {}}
        first = await trade_engine.execute_trade(GUILD, A, offer_a, B, offer_b, idempotency_key="same")
        second = await trade_engine.execute_trade(GUILD, A, offer_a, B, offer_b, idempotency_key="same")
        self.assertEqual(first["trade_id"], second["trade_id"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(await self.balances(), [(A, 65, 8), (B, 135, 12)])
        async with aiosqlite.connect(database.DB_PATH) as db:
            rows = await (await db.execute("SELECT id,user_id,currency,amount,type FROM transaction_ledger ORDER BY id")).fetchall()
        self.assertEqual(len(rows), 8)
        row_id = next(r[0] for r in rows if r[4] == "transfer_out" and r[2] == "balance")
        result = await ledger.reverse_transaction(row_id, GUILD, reversed_by=999)
        self.assertTrue(result["success"], result)
        self.assertFalse((await ledger.reverse_transaction(row_id, GUILD))["success"])
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM transaction_ledger WHERE type='reversal'")).fetchone())[0], 2)

    async def test_event_debt_survives_crash_before_delivery_and_retry_is_duplicate_safe(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO events(id,guild_id,title,type,reward_type,reward_value,max_winners) VALUES (1,?,'Race','button_race','coins','7',1)", (GUILD,))
            await db.commit()
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=A, display_name="A", mention="<@100>"),
            guild=SimpleNamespace(id=GUILD), client=object(),
            message=SimpleNamespace(edit=AsyncMock()), channel=SimpleNamespace(send=AsyncMock()),
            response=SimpleNamespace(send_message=AsyncMock()))
        view = events_mod.ButtonRaceView(1, 1, "coins", "7")
        # Crash after the winner/debt commit, before the delivery phase.
        with patch("utils.pending_rewards.retry", new=AsyncMock(side_effect=RuntimeError("simulated restart"))):
            with self.assertRaisesRegex(RuntimeError, "simulated restart"):
                await view.children[0].callback(interaction)
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT status FROM pending_rewards")).fetchone())[0], "pending")
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM event_winners")).fetchone())[0], 1)
        self.assertEqual((await pending.retry(object(), GUILD, A))["delivered"], 1)
        self.assertEqual((await pending.retry(object(), GUILD, A))["delivered"], 0)
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, A))).fetchone())[0], 7)
        retry = SimpleNamespace(**{**interaction.__dict__, "response": SimpleNamespace(send_message=AsyncMock())})
        await events_mod.ButtonRaceView(1, 2, "coins", "7").children[0].callback(retry)
        self.assertIn("already claimed", retry.response.send_message.await_args.args[0])
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, A))).fetchone())[0], 7)

    async def test_concurrent_duplicate_event_claims_create_one_debt_and_one_payment(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO events(id,guild_id,title,type,reward_type,reward_value,max_winners) VALUES (1,?,'Race','button_race','coins','7',2)", (GUILD,))
            await db.commit()
        def interaction():
            return SimpleNamespace(
                user=SimpleNamespace(id=A, display_name="A", mention="<@100>"),
                guild=SimpleNamespace(id=GUILD), client=object(),
                message=SimpleNamespace(edit=AsyncMock()), channel=SimpleNamespace(send=AsyncMock()),
                response=SimpleNamespace(send_message=AsyncMock()))
        first, second = interaction(), interaction()
        await asyncio.gather(events_mod.ButtonRaceView(1, 2, "coins", "7").children[0].callback(first),
                             events_mod.ButtonRaceView(1, 2, "coins", "7").children[0].callback(second))
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM event_winners")).fetchone())[0], 1)
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM pending_rewards")).fetchone())[0], 1)
            self.assertEqual((await (await db.execute("SELECT balance FROM economy WHERE guild_id=? AND user_id=?", (GUILD, A))).fetchone())[0], 7)

    def ticket_interaction(self, user_id=A):
        role = HashableNamespace(id=900, mention="<@&900>")
        user = HashableNamespace(id=user_id, name="member", display_name="Member",
                               mention=f"<@{user_id}>", roles=[role])
        channel = SimpleNamespace(id=500, edit=AsyncMock(), delete=AsyncMock(),
                                  send=AsyncMock(), set_permissions=AsyncMock())
        guild = HashableNamespace(id=GUILD, name="Guild", default_role=object(), me=object(),
                                get_role=lambda rid: role if rid == 900 else None,
                                create_text_channel=AsyncMock(return_value=channel))
        return HashableNamespace(user=user, guild=guild, channel=channel,
                               response=SimpleNamespace(send_message=AsyncMock()))

    async def test_ticket_creation_is_capacity_atomic(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO ticket_categories(guild_id,name,viewer_roles,closer_roles,auto_assign_roles,open_embed,enabled) VALUES (?,'Support','[]','[]','[]','{}',1)", (GUILD,))
            await db.commit()
        first, second = self.ticket_interaction(), self.ticket_interaction()
        # Both Discord creates succeed; only one capacity reservation may win.
        first.guild.create_text_channel.side_effect = lambda **kwargs: SimpleNamespace(id=501, mention="<#501>", delete=AsyncMock(), send=AsyncMock())
        second.guild.create_text_channel.side_effect = lambda **kwargs: SimpleNamespace(id=502, mention="<#502>", delete=AsyncMock(), send=AsyncMock())
        await asyncio.gather(tickets_mod.create_ticket(first, "Support"),
                             tickets_mod.create_ticket(second, "Support"))
        async with aiosqlite.connect(database.DB_PATH) as db:
            rows = await (await db.execute("SELECT channel_id,status FROM tickets ORDER BY id")).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "open")
        self.assertEqual(first.guild.create_text_channel.await_count + second.guild.create_text_channel.await_count, 1)

    async def test_ticket_category_role_denial_does_not_reserve_capacity(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO ticket_categories(guild_id,name,viewer_roles,closer_roles,auto_assign_roles,open_embed,enabled,required_role_id) VALUES (?,'Support','[]','[]','[]','{}',1,777)", (GUILD,))
            await db.commit()
        interaction = self.ticket_interaction()
        await tickets_mod.create_ticket(interaction, "Support")
        interaction.guild.create_text_channel.assert_not_awaited()
        self.assertIn("don't have permission", interaction.response.send_message.await_args.args[0])
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM tickets")).fetchone())[0], 0)

    async def test_ticket_discord_creation_failure_releases_capacity_reservation(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO ticket_categories(guild_id,name,viewer_roles,closer_roles,auto_assign_roles,open_embed,enabled) VALUES (?,'Support','[]','[]','[]','{}',1)", (GUILD,))
            await db.commit()
        interaction = self.ticket_interaction()
        interaction.guild.create_text_channel = AsyncMock(side_effect=RuntimeError("Discord unavailable"))
        await tickets_mod.create_ticket(interaction, "Support")
        async with aiosqlite.connect(database.DB_PATH) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM tickets")).fetchone())[0], 0)
        self.assertIn("could not be created", interaction.response.send_message.await_args.args[0])

    async def test_ticket_open_works_in_guild_with_no_categories(self):
        # Regression: the Open Ticket button calls create_ticket(..., "General Support")
        # when a guild has no categories; that default must still create a ticket.
        interaction = self.ticket_interaction()
        interaction.guild.create_text_channel.side_effect = lambda **kw: SimpleNamespace(
            id=601, mention="<#601>", delete=AsyncMock(), send=AsyncMock())
        await tickets_mod.create_ticket(interaction, "General Support")
        interaction.guild.create_text_channel.assert_awaited_once()
        async with aiosqlite.connect(database.DB_PATH) as db:
            rows = await (await db.execute("SELECT channel_id,status FROM tickets")).fetchall()
        self.assertEqual(rows, [(601, "open")])

    async def test_ticket_deleted_category_is_refused_when_others_exist(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO ticket_categories(guild_id,name,viewer_roles,closer_roles,auto_assign_roles,open_embed,enabled) VALUES (?,'Support','[]','[]','[]','{}',1)", (GUILD,))
            await db.commit()
        interaction = self.ticket_interaction()
        await tickets_mod.create_ticket(interaction, "General Support")
        interaction.guild.create_text_channel.assert_not_awaited()
        self.assertIn("no longer available", interaction.response.send_message.await_args.args[0])

    async def test_ticket_claim_is_single_winner(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO tickets(guild_id,channel_id,user_id,staff_role_id,status) VALUES (?,?,?,?,'open')", (GUILD, 500, A, 900))
            await db.commit()
        first, second = self.ticket_interaction(STAFF), self.ticket_interaction(B)
        second.user.roles = []
        view = tickets_mod.TicketControlView()
        button = next(item for item in view.children if item.custom_id == "ticket_claim")
        await asyncio.gather(button.callback(first), button.callback(second))
        async with aiosqlite.connect(database.DB_PATH) as db:
            claimed = (await (await db.execute("SELECT claimed_by FROM tickets WHERE channel_id=500")).fetchone())[0]
        self.assertIn(claimed, (A, STAFF))

    async def test_add_member_fails_closed_on_missing_deleted_role_and_api_error(self):
        cog = object.__new__(tickets_mod.Tickets)
        command = tickets_mod.Tickets.ticket_add.callback
        for mode in ("missing", "deleted", "forbidden"):
            async with aiosqlite.connect(database.DB_PATH) as db:
                await db.execute("DELETE FROM ticket_settings")
                await db.execute("INSERT INTO ticket_settings(guild_id,support_role_id,max_per_user,name_format) VALUES (?,900,1,'ticket-{number}')", (GUILD,))
                await db.commit()
            interaction = self.ticket_interaction(STAFF)
            if mode == "missing":
                async with aiosqlite.connect(database.DB_PATH) as db:
                    await db.execute("DELETE FROM ticket_settings")
                    await db.commit()
            elif mode == "deleted":
                interaction.guild.get_role = lambda rid: None
            else:
                interaction.channel.set_permissions = AsyncMock(side_effect=RuntimeError("Discord API failure"))
            # Call the callback directly so decorator-level permission checks
            # cannot mask the configuration/role fail-closed behavior.
            await command(cog, interaction, SimpleNamespace(mention="<@400>"))
            message = interaction.response.send_message.await_args.args[0]
            self.assertIn("Could not add" if mode == "forbidden" else "Only configured", message)
            if mode != "forbidden":
                interaction.channel.set_permissions.assert_not_awaited()

    async def test_scheduler_restart_recovers_lease_and_repeat_does_not_burst(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by) VALUES (1,?,?,'hello',?,'none',1,999)", (GUILD, 500, past))
            await db.execute("INSERT INTO scheduled_messages(id,guild_id,channel_id,message_text,send_at,repeat_type,repeat_interval,created_by) VALUES (2,?,?,'repeat',?,'daily',1,999)", (GUILD, 500, past))
            await db.commit()
        old = object.__new__(scheduler_mod.Scheduler)
        one, repeat = await old._claim_due(1), await old._claim_due(2)
        self.assertIsNotNone(one)
        self.assertIsNotNone(repeat)
        async with aiosqlite.connect(database.DB_PATH) as db:
            for row_id in (1, 2):
                raw = (await (await db.execute("SELECT last_sent FROM scheduled_messages WHERE id=?", (row_id,))).fetchone())[0]
                lease = json.loads(raw)
                lease["started_at"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
                await db.execute("UPDATE scheduled_messages SET last_sent=? WHERE id=?", (json.dumps(lease), row_id))
            await db.commit()
        restarted = object.__new__(scheduler_mod.Scheduler)
        restarted.bot = SimpleNamespace(get_channel=lambda _cid: SimpleNamespace(send=AsyncMock()))
        self.assertIsNone(await restarted._claim_due(1))  # expired lease recovered
        self.assertIsNone(await restarted._claim_due(2))  # recovered, NOT skipped
        async with aiosqlite.connect(database.DB_PATH) as db:
            rows = await (await db.execute("SELECT id, send_at FROM scheduled_messages ORDER BY id")).fetchall()
        # The interrupted occurrence is restored exactly (never lost), for one-shot AND repeating rows.
        self.assertEqual([r[1] for r in rows], [past, past])
        claimed = await restarted._claim_due(2)
        self.assertIsNotNone(claimed)
        await restarted._mark_sent(2, claimed["claim_token"])
        async with aiosqlite.connect(database.DB_PATH) as db:
            next_send = (await (await db.execute("SELECT send_at FROM scheduled_messages WHERE id=2")).fetchone())[0]
        self.assertGreater(next_send, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))  # no burst after

    async def test_restore_failure_preserves_destination_wal_shm_and_reopens(self):
        root = Path(_TMP.name)
        source = root / "source-restore.db"
        destination = root / "dest-restore.db"
        with sqlite3.connect(source) as db:
            db.execute("CREATE TABLE probe(value TEXT)")
            db.execute("INSERT INTO probe VALUES ('new')")
        writer = sqlite3.connect(destination)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE probe(value TEXT)")
        writer.execute("INSERT INTO probe VALUES ('old')")
        writer.commit()
        # Snapshot an unclean-shutdown WAL state, then close every handle so
        # restore is tested under its actual stopped-services contract.
        snapshot = {suffix: Path(str(destination) + suffix).read_bytes()
                    for suffix in ("", "-wal", "-shm")}
        writer.close()
        for suffix, content in snapshot.items():
            Path(str(destination) + suffix).write_bytes(content)
        old_wal, old_shm = snapshot["-wal"], snapshot["-shm"]
        import utils.backup_restore as restore_mod
        real_replace = os.replace
        def fail_main(src, dst):
            if str(dst) == str(destination):
                raise OSError("injected replacement failure")
            return real_replace(src, dst)
        with patch.object(restore_mod.os, "replace", side_effect=fail_main):
            with self.assertRaisesRegex(OSError, "injected replacement failure"):
                await restore_sqlite_database(str(source), str(destination), force=True, confirm_stopped=True)
        self.assertEqual(Path(str(destination) + "-wal").read_bytes(), old_wal)
        self.assertEqual(Path(str(destination) + "-shm").read_bytes(), old_shm)
        with sqlite3.connect(destination) as db:
            self.assertEqual(db.execute("SELECT value FROM probe").fetchone()[0], "old")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertTrue((await restore_sqlite_database(str(source), str(destination), force=True, confirm_stopped=True))["ok"])
        with sqlite3.connect(destination) as db:
            self.assertEqual(db.execute("SELECT value FROM probe").fetchone()[0], "new")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertFalse(Path(str(destination) + ".restore-journal.json").exists())

    async def test_restore_process_kill_is_recovered_before_reopen(self):
        from utils.backup_restore import _recover_interrupted_restore
        root = Path(_TMP.name)
        source = root / "source-crash.db"
        destination = root / "dest-crash.db"
        with sqlite3.connect(source) as db:
            db.execute("CREATE TABLE probe(value TEXT)")
            db.execute("INSERT INTO probe VALUES ('new')")
        with sqlite3.connect(destination) as db:
            db.execute("CREATE TABLE probe(value TEXT)")
            db.execute("INSERT INTO probe VALUES ('old')")
        child = r"""
import os, sys
from utils.backup_restore import restore_sqlite_database
import utils.backup_restore as mod
real = os.replace
def crash(src, dst):
    if str(dst) == sys.argv[2] and '.nilive-restore-' in str(src):
        os._exit(99)
    return real(src, dst)
mod.os.replace = crash
import asyncio
asyncio.run(restore_sqlite_database(sys.argv[1], sys.argv[2], force=True, confirm_stopped=True))
"""
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1]))
        result = await asyncio.to_thread(subprocess.run,
            [sys.executable, "-c", child, str(source), str(destination)],
            env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 99, result.stderr)
        self.assertTrue(Path(str(destination) + ".restore-journal.json").exists())
        _recover_interrupted_restore(str(destination))
        with sqlite3.connect(destination) as db:
            self.assertEqual(db.execute("SELECT value FROM probe").fetchone()[0], "old")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertTrue((await restore_sqlite_database(str(source), str(destination), force=True, confirm_stopped=True))["ok"])


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
