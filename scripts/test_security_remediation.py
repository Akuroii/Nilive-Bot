"""Focused regressions for Dashboard authorization, moderator scope and XSS.

Run with: python scripts/test_security_remediation.py
All state is isolated in a temporary SQLite database; Discord is mocked.
"""
import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_TMP = tempfile.TemporaryDirectory(prefix="nilive-security-remediation-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "dashboard.db")
os.environ["OWNER_ID"] = "999,998"
os.environ["DEV_ID"] = "997"
os.environ["SECRET_KEY"] = "test-only-secret-key-not-a-production-credential"

import aiosqlite
import database
import dashboard.permissions as permissions
from dashboard.app import app
from database import GuildAccessState


class SecurityRemediationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db_path = database.DB_PATH
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("CREATE TABLE IF NOT EXISTS bot_guilds (guild_id INTEGER PRIMARY KEY, owner_id INTEGER)")
            await db.execute("CREATE TABLE IF NOT EXISTS dashboard_users (guild_id INTEGER, user_id INTEGER, permission_level TEXT, added_by_name TEXT, enabled INTEGER DEFAULT 1)")
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_du_unique ON dashboard_users(guild_id, user_id)")
            await db.execute("DELETE FROM bot_guilds")
            await db.execute("DELETE FROM dashboard_users")
            await db.commit()
        await database.record_bot_guild_join(10, "Test guild", None, owner_id=100)
        self.permission_patch = patch.object(
            permissions, "check_bot_guild_access_atomic",
            new=AsyncMock(return_value=GuildAccessState.INSTALLED))
        self.access = self.permission_patch.start()

    async def asyncTearDown(self):
        self.permission_patch.stop()

    async def grant(self, user_id, level="admin"):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, ?, ?, 'manual', 1)", (user_id, level))
            await db.commit()

    async def test_all_non_trusted_grants_fail_closed_without_atomic_installation(self):
        await self.grant(200)
        for state in (GuildAccessState.INDETERMINATE, GuildAccessState.CONFIRMED_NO_ACCESS):
            self.access.return_value = state
            self.assertIsNone(await permissions._get_permission_level(10, 200))

    async def test_current_and_former_owner_grants_are_validated_against_discord(self):
        await self.grant(100, "owner")
        await self.grant(200, "owner")
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE dashboard_users SET added_by_name='guild-owner-sync'")
            await db.commit()
        self.assertEqual(await permissions._get_permission_level(10, 100), "owner")
        self.assertIsNone(await permissions._get_permission_level(10, 200))

    async def test_manual_owner_delegation_remains_supported_but_requires_installation(self):
        await self.grant(200, "owner")
        self.assertEqual(await permissions._get_permission_level(10, 200), "owner")
        self.access.return_value = GuildAccessState.INDETERMINATE
        self.assertIsNone(await permissions._get_permission_level(10, 200))

    async def test_guild_metadata_owner_update_keeps_transfer_authorization_consistent(self):
        await database.add_guild_owner(10, 100)
        await database.record_bot_guild_update(
            10, "Renamed guild", None, owner_id=200)
        await database.add_guild_owner(10, 200)
        self.assertEqual(await permissions._get_permission_level(10, 200), "owner")
        self.assertIsNone(await permissions._get_permission_level(10, 100))
        async with aiosqlite.connect(self.db_path) as db:
            owner_id = await (await db.execute(
                "SELECT owner_id FROM bot_guilds WHERE guild_id=10"
            )).fetchone()
        self.assertEqual(owner_id, (200,))

    async def test_promoted_owner_becomes_sync_owned_and_manual_owner_provenance_survives(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, 200, 'admin', 'manual', 1)")
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, 400, 'owner', 'manual', 1)")
            await db.commit()
        await database.add_guild_owner(10, 200)
        async with aiosqlite.connect(self.db_path) as db:
            promoted = await (await db.execute(
                "SELECT permission_level, added_by_name FROM dashboard_users WHERE guild_id=10 AND user_id=200"
            )).fetchone()
            delegated = await (await db.execute(
                "SELECT permission_level, added_by_name, enabled FROM dashboard_users WHERE guild_id=10 AND user_id=400"
            )).fetchone()
        self.assertEqual(promoted, ("owner", "guild-owner-sync"))
        self.assertEqual(delegated, ("owner", "manual", 1))

        await database.add_guild_owner(10, 500)
        async with aiosqlite.connect(self.db_path) as db:
            former = await (await db.execute(
                "SELECT enabled FROM dashboard_users WHERE guild_id=10 AND user_id=200"
            )).fetchone()
        self.assertEqual(former, (0,))
        self.assertEqual(await permissions._get_permission_level(10, 400), "owner")

    async def test_visible_bot_owner_does_not_evict_guild_owner_or_other_visible_owners(self):
        await database.add_guild_owner(10, 100)
        await database.add_guild_owner(10, 999, revoke_previous=False)
        await database.add_guild_owner(10, 998, revoke_previous=False)
        async with aiosqlite.connect(self.db_path) as db:
            rows = await (await db.execute(
                "SELECT user_id, enabled FROM dashboard_users ORDER BY user_id"
            )).fetchall()
        self.assertEqual(rows, [(100, 1), (998, 1), (999, 1)])
        # A later real ownership transfer revokes the former guild owner but
        # preserves bot-wide trusted owners.
        await database.add_guild_owner(10, 200)
        async with aiosqlite.connect(self.db_path) as db:
            rows = await (await db.execute(
                "SELECT user_id, enabled FROM dashboard_users ORDER BY user_id"
            )).fetchall()
        self.assertEqual(rows, [(100, 0), (200, 1), (998, 1), (999, 1)])

    async def test_owner_sync_revokes_former_synced_owner_without_touching_manual_grants(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, 100, 'owner', 'guild-owner-sync', 1)")
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, 300, 'admin', 'manual', 1)")
            await db.commit()
        await database.add_guild_owner(10, 200)
        await database.add_guild_owner(10, 200)
        async with aiosqlite.connect(self.db_path) as db:
            rows = await (await db.execute("SELECT user_id, permission_level, added_by_name, enabled FROM dashboard_users ORDER BY user_id")).fetchall()
        self.assertEqual(rows, [
            (100, "owner", "guild-owner-sync", 0),
            (200, "owner", "guild-owner-sync", 1),
            (300, "admin", "manual", 1),
        ])


class ModeratorAndXssTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session.update({
                "user": {"id": "200", "username": "moderator"},
                "guild_id": 10,
                "csrf_token": "test-csrf",
                "logged_in": True,
            })

    def test_moderation_action_metadata_requires_admin(self):
        from utils.permissions import LEVEL_ADMIN, PAGE_PERMISSIONS
        self.assertEqual(PAGE_PERMISSIONS["moderation_action"], LEVEL_ADMIN)

    def test_moderator_cannot_execute_administrative_api_actions(self):
        endpoints = [
            ("/api/moderation/quick-action", {"action": "ban", "user_id": "123"}),
            ("/api/moderation/clear-warnings", {"user_id": "123"}),
            ("/api/tickets/claim/1", {}),
            ("/api/tickets/transfer/1", {"to_user": "123"}),
            ("/api/tickets/tag/1", {"tags": []}),
        ]
        with patch("dashboard.auth.is_session_valid", return_value=True), \
             patch("dashboard.auth.refresh_session_if_needed"), \
             patch.object(permissions, "_get_permission_level", new=AsyncMock(return_value="moderator")), \
             patch("dashboard.api.moderation._req.post") as discord_post:
            for path, payload in endpoints:
                response = self.client.post(path, json=payload, headers={
                    "X-CSRF-Token": "test-csrf", "X-Guild-ID": "10"})
                self.assertEqual(response.status_code, 403, (path, response.data))
            discord_post.assert_not_called()

    def test_moderator_retains_read_only_ticket_access(self):
        with patch("dashboard.auth.is_session_valid", return_value=True), \
             patch("dashboard.auth.refresh_session_if_needed"), \
             patch.object(permissions, "_get_permission_level", new=AsyncMock(return_value="moderator")):
            response = self.client.get("/api/tickets/ratings", headers={"X-Guild-ID": "10"})
        self.assertEqual(response.status_code, 200, response.data)

    def test_currency_name_is_escaped_in_leaderboard_empty_state(self):
        from dashboard.api.economy_shop import economy_leaderboard_diamonds_partial
        malicious = '<img src=x onerror="window.pwned=1">'
        with app.test_request_context("/api/economy/leaderboard-diamonds"), \
             patch("dashboard.permissions.session", {"guild_id": 10}), \
             patch("dashboard.utils.currency_ctx.resolved", return_value={
                 "coins": {"name": "Coins", "emoji": "C"},
                 "diamonds": {"name": malicious, "emoji": "D"}}):
            html = economy_leaderboard_diamonds_partial.__wrapped__()
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)
        self.assertIn("onerror=", html)  # present only as escaped text

    def test_unicode_currency_name_remains_unchanged(self):
        from dashboard.api.economy_shop import economy_leaderboard_diamonds_partial
        name = "جوهرة 💎"
        with app.test_request_context("/api/economy/leaderboard-diamonds"), \
             patch("dashboard.permissions.session", {"guild_id": 10}), \
             patch("dashboard.utils.currency_ctx.resolved", return_value={
                 "coins": {"name": "Coins", "emoji": "C"},
                 "diamonds": {"name": name, "emoji": "D"}}):
            html = economy_leaderboard_diamonds_partial.__wrapped__()
        self.assertIn(name, html)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
