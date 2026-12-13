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

    async def test_manual_grants_do_not_depend_on_install_state(self):
        # Install-state gating of ORDINARY grants is intentionally NOT part of
        # this remediation (it would lock admins out while the bot syncs).
        await self.grant(200)
        for state in (GuildAccessState.INDETERMINATE, GuildAccessState.CONFIRMED_NO_ACCESS):
            self.access.return_value = state
            self.assertEqual(await permissions._get_permission_level(10, 200), "admin")

    async def test_current_and_former_owner_grants_are_validated_against_discord(self):
        await self.grant(100, "owner")
        await self.grant(200, "owner")
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("UPDATE dashboard_users SET added_by_name='guild-owner-sync'")
            await db.commit()
        self.assertEqual(await permissions._get_permission_level(10, 100), "owner")
        self.assertIsNone(await permissions._get_permission_level(10, 200))

    async def test_manual_owner_delegation_remains_supported(self):
        await self.grant(200, "owner")
        self.assertEqual(await permissions._get_permission_level(10, 200), "owner")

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

    async def test_manual_admin_who_becomes_owner_keeps_manual_grant_after_transfer(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, 200, 'admin', 'manual', 1)")
            await db.execute("INSERT INTO dashboard_users (guild_id, user_id, permission_level, added_by_name, enabled) VALUES (10, 400, 'owner', 'manual', 1)")
            await db.commit()
        # 200 becomes the live Discord owner: owner-level now, manual row untouched.
        await database.record_bot_guild_update(10, "g", None, owner_id=200)
        await database.add_guild_owner(10, 200)
        async with aiosqlite.connect(self.db_path) as db:
            row = await (await db.execute(
                "SELECT permission_level, added_by_name, enabled FROM dashboard_users WHERE guild_id=10 AND user_id=200")).fetchone()
        self.assertEqual(row, ("admin", "manual", 1))
        self.assertEqual(await permissions._get_permission_level(10, 200), "owner")
        # Ownership moves away: 200 falls back to the manual admin grant, not to nothing.
        await database.record_bot_guild_update(10, "g", None, owner_id=500)
        await database.add_guild_owner(10, 500)
        self.assertEqual(await permissions._get_permission_level(10, 200), "admin")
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

    def test_moderator_keeps_moderator_level_actions(self):
        from utils.permissions import LEVEL_MODERATOR, PAGE_PERMISSIONS
        self.assertEqual(PAGE_PERMISSIONS["moderation_action"], LEVEL_MODERATOR)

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
