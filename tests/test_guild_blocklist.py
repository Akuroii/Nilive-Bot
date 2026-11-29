"""Focused tests for the owner/developer guild-removal + blocklist feature.

Run: python tests/test_guild_blocklist.py

Discord is never contacted: every `DELETE https://discord.com/api/v10/users/@me/guilds/{id}`
call is mocked. The shared SQLite database is a per-run temp file (DATABASE_PATH is set
before any project import).
"""
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_TMP = tempfile.mkdtemp(prefix="nilive-blocklist-")
os.environ["OWNER_ID"] = "704453350384730237"
os.environ["DEV_ID"] = "555000111222333"
os.environ["SECRET_KEY"] = "test-secret-key-0123456789abcdef0123456789abcdef"
os.environ["DATABASE_PATH"] = os.path.join(_TMP, "blocklist.db")
os.environ["DASHBOARD_DEMO_LOGIN"] = "0"
os.environ["DISCORD_TOKEN"] = "test-fake-bot-token"
for _var in ("ALLOWED_GUILD_IDS", "GUILD_ALLOWLIST_MODE",
             "SUPER_ADMIN_USER_IDS", "BACKUP_TRUSTED_USER_IDS"):
    os.environ.pop(_var, None)

import aiosqlite  # noqa: E402
from database import (  # noqa: E402
    DB_PATH, init_db, sync_bot_guilds, restore_bot_sync_state,
)
from utils import guild_allowlist, guild_blocklist  # noqa: E402
from dashboard.app import app  # noqa: E402
from dashboard.utils.async_utils import run_async  # noqa: E402

OWNER = 704453350384730237
DEV = 555000111222333
ORDINARY = 1111222233334444
INSTALLED = 900100200200200201
INSTALLED_TWO = 900100200200200202
INSTALLED_THREE = 900100200200200203
CSRF = "test-csrf-token"
DISCORD_DELETE = "https://discord.com/api/v10/users/@me/guilds/{}"


def _seed():
    run_async(init_db())

    async def reset():
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM dashboard_users")
            await db.execute("DELETE FROM bot_guilds")
            await db.execute("DELETE FROM bot_sync_state")
            await db.execute("DELETE FROM blocked_guilds")
            await db.execute("DELETE FROM audit_log")
            await db.commit()
    run_async(reset())
    run_async(sync_bot_guilds([
        {"guild_id": INSTALLED, "name": "Installed One", "icon": None, "owner_id": 5, "member_count": 9},
        {"guild_id": INSTALLED_TWO, "name": "Installed Two", "icon": None, "owner_id": 6, "member_count": 9},
        {"guild_id": INSTALLED_THREE, "name": "Installed Three", "icon": None, "owner_id": 7, "member_count": 9},
    ], authoritative=True))
    run_async(restore_bot_sync_state())


def _login(client, user_id):
    with client.session_transaction() as s:
        s.clear()
        s["user"] = {"id": str(user_id), "username": "u", "avatar": None}
        s["expires_at"] = time.time() + 3600
        s["csrf_token"] = CSRF


def _blocked_row(guild_id):
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute(
            "SELECT guild_id, guild_name, reason, blocked_by FROM blocked_guilds WHERE guild_id = ?",
            (guild_id,)).fetchone()
    return row


def _audit_rows(guild_id):
    with sqlite3.connect(DB_PATH) as db:
        return db.execute(
            "SELECT user_id, action, target_id, target_name FROM audit_log WHERE guild_id = ?",
            (guild_id,)).fetchall()


def _discord_ok(status_code=204, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    return resp


def _post(client, guild_id, body, csrf=CSRF):
    headers = {"X-CSRF-Token": csrf} if csrf is not None else {}
    return client.post(f"/api/remove-bot/{guild_id}", json=body, headers=headers)


class BlocklistDashboardTests(unittest.TestCase):
    def setUp(self):
        _seed()
        self.client = app.test_client()

    # ── Authorization ──────────────────────────────────────────────────────
    def test_owner_can_remove_bot(self):
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete",
                   return_value=_discord_ok(204)) as mock_delete:
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One", "guild_name": "Installed One",
                          "reason": "test removal"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertTrue(resp.get_json()["success"])
        self.assertTrue(resp.get_json()["blocked"])
        mock_delete.assert_called_once()
        args, kwargs = mock_delete.call_args
        self.assertEqual(args[0], DISCORD_DELETE.format(INSTALLED))
        self.assertTrue(kwargs["headers"]["Authorization"].startswith("Bot "))
        self.assertEqual(kwargs.get("timeout"), 10)

    def test_developer_can_remove_bot(self):
        _login(self.client, DEV)
        with patch("dashboard.api.guild_removal._req.delete",
                   return_value=_discord_ok(204)) as mock_delete:
            resp = _post(self.client, INSTALLED_TWO,
                         {"confirmation": "Installed Two", "guild_name": "Installed Two"})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertTrue(resp.get_json()["success"])
        row = _blocked_row(INSTALLED_TWO)
        self.assertIsNotNone(row)
        self.assertEqual(row[3], DEV)  # blocked_by records the developer

    def test_unauthorized_user_rejected(self):
        _login(self.client, ORDINARY)
        with patch("dashboard.api.guild_removal._req.delete") as mock_delete:
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One", "guild_name": "Installed One"})
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(resp.get_json()["success"])
        self.assertIsNone(_blocked_row(INSTALLED))
        mock_delete.assert_not_called()

    def test_unauthenticated_rejected(self):
        # CSRF must pass (valid session token + header) so the request reaches
        # the route's own authentication gate, which is what this asserts.
        with self.client.session_transaction() as s:
            s.clear()
            s["csrf_token"] = CSRF  # no "user" — session is not authenticated
        with patch("dashboard.api.guild_removal._req.delete") as mock_delete:
            resp = self.client.post(f"/api/remove-bot/{INSTALLED}",
                                    json={"confirmation": "Installed One"},
                                    headers={"X-CSRF-Token": CSRF})
        self.assertEqual(resp.status_code, 401)
        self.assertIsNone(_blocked_row(INSTALLED))
        mock_delete.assert_not_called()

    def test_csrf_rejection(self):
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete") as mock_delete:
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One", "guild_name": "Installed One"},
                         csrf=None)
        self.assertEqual(resp.status_code, 403)
        self.assertIsNone(_blocked_row(INSTALLED))
        mock_delete.assert_not_called()

    def test_allowlisted_guild_rejected(self):
        os.environ["ALLOWED_GUILD_IDS"] = str(INSTALLED_THREE)
        guild_allowlist.get_config.cache_clear()
        try:
            _login(self.client, OWNER)
            with patch("dashboard.api.guild_removal._req.delete") as mock_delete:
                resp = _post(self.client, INSTALLED_THREE,
                             {"confirmation": "Installed Three", "guild_name": "Installed Three"})
            self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True))
            self.assertIn("ALLOWED_GUILD_IDS", resp.get_json()["error"])
            self.assertIsNone(_blocked_row(INSTALLED_THREE))
            mock_delete.assert_not_called()
        finally:
            os.environ.pop("ALLOWED_GUILD_IDS", None)
            guild_allowlist.get_config.cache_clear()

    # ── Block + remove semantics ───────────────────────────────────────────
    def test_successful_block_and_removal(self):
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete",
                   return_value=_discord_ok(204)):
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One", "reason": "the reason"})
        self.assertEqual(resp.status_code, 200)
        body = resp.get_json()
        self.assertEqual(body["status"], "removed")
        row = _blocked_row(INSTALLED)
        self.assertIsNotNone(row)
        self.assertEqual(row[1], "Installed One")   # guild_name
        self.assertEqual(row[2], "the reason")      # reason
        self.assertEqual(row[3], OWNER)             # blocked_by
        audit = _audit_rows(INSTALLED)
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0][0], OWNER)
        self.assertIn("Remove Bot", audit[0][1])

    def test_discord_404_is_idempotent_success(self):
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete",
                   return_value=_discord_ok(404, {"message": "Unknown Guild", "code": 10004})):
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["status"], "already_absent")
        self.assertIsNotNone(_blocked_row(INSTALLED))

    def test_discord_api_failure_preserves_block(self):
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete",
                   return_value=_discord_ok(500, {"message": "Internal Server Error"})):
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One"})
        self.assertEqual(resp.status_code, 502)
        body = resp.get_json()
        self.assertFalse(body["success"])
        self.assertTrue(body["blocked"])
        # The whole point of blocking BEFORE removal: the block survives failure.
        self.assertIsNotNone(_blocked_row(INSTALLED))

    def test_discord_timeout_preserves_block(self):
        import requests as _requests
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete",
                   side_effect=_requests.Timeout("timed out")):
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "Installed One"})
        self.assertEqual(resp.status_code, 502)
        self.assertTrue(resp.get_json()["blocked"])
        self.assertIsNotNone(_blocked_row(INSTALLED))

    def test_confirmation_mismatch_rejected_before_any_write(self):
        _login(self.client, OWNER)
        with patch("dashboard.api.guild_removal._req.delete") as mock_delete:
            resp = _post(self.client, INSTALLED,
                         {"confirmation": "installed one", "guild_name": "Installed One"})
        self.assertEqual(resp.status_code, 422)
        self.assertIsNone(_blocked_row(INSTALLED))
        mock_delete.assert_not_called()

    # ── Gateway-side enforcement (join + startup sweep) ────────────────────
    def test_blocked_guild_leaves_immediately_on_join(self):
        run_async(guild_blocklist.block_guild(INSTALLED, "Installed One", "test", OWNER))
        guild = MagicMock()
        guild.id = INSTALLED
        guild.name = "Installed One"
        guild.leave = AsyncMock()
        keep = asyncio.run(guild_blocklist.handle_join(guild))
        self.assertFalse(keep)
        guild.leave.assert_awaited_once()

    def test_unblocked_guild_stays_on_join(self):
        guild = MagicMock()
        guild.id = 424242424242424242
        guild.name = "Some Random Server"
        guild.leave = AsyncMock()
        keep = asyncio.run(guild_blocklist.handle_join(guild))
        self.assertTrue(keep)
        guild.leave.assert_not_called()

    def test_startup_sweep_leaves_blocked_connected_guilds(self):
        run_async(guild_blocklist.block_guild(INSTALLED, "Installed One", "test", OWNER))

        def _guild(gid, name):
            g = MagicMock()
            g.id = gid
            g.name = name
            g.leave = AsyncMock()
            return g

        blocked = _guild(INSTALLED, "Installed One")
        other = _guild(INSTALLED_TWO, "Installed Two")
        bot = MagicMock()
        bot.guilds = [blocked, other]
        left = asyncio.run(guild_blocklist.run_sweep(bot))
        self.assertEqual(left, [INSTALLED])
        blocked.leave.assert_awaited_once()
        other.leave.assert_not_called()

    def test_startup_sweep_survives_leave_failures(self):
        run_async(guild_blocklist.block_guild(INSTALLED, "Installed One", "test", OWNER))
        failing = MagicMock()
        failing.id = INSTALLED
        failing.name = "Installed One"
        failing.leave = AsyncMock(side_effect=RuntimeError("gateway gone"))
        bot = MagicMock()
        bot.guilds = [failing]
        left = asyncio.run(guild_blocklist.run_sweep(bot))  # must not raise
        self.assertEqual(left, [])

    # ── Invite path + discovery badges ─────────────────────────────────────
    def test_invite_refused_for_blocked_guild(self):
        _login(self.client, ORDINARY)  # invite URLs are for any signed-in user
        run_async(guild_blocklist.block_guild(INSTALLED, "Installed One", "test", OWNER))
        resp = self.client.get(f"/api/invite-bot/{INSTALLED}")
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(resp.get_json()["blocked"])
        # Unblocked guilds still get an invite URL.
        resp = self.client.get(f"/api/invite-bot/{INSTALLED_TWO}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("oauth2/authorize", resp.get_json()["url"])

    def test_user_servers_payload_marks_blocked_and_can_remove(self):
        _login(self.client, OWNER)
        run_async(guild_blocklist.block_guild(INSTALLED, "Installed One", "test", OWNER))
        resp = self.client.get("/api/user/servers")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["can_remove_bot"])
        guild_dict = {int(s["id"]): s for s in data["servers"]}
        # The owner has no Discord OAuth here, so the discovery merge falls back
        # to the bot-guild list (category may be access_required or active) —
        # either way the blocked badge is exposed server-side.
        self.assertTrue(guild_dict[INSTALLED]["blocked"])
        self.assertFalse(guild_dict[INSTALLED_TWO]["blocked"])

    def test_user_servers_can_remove_bot_false_for_ordinary_user(self):
        _login(self.client, ORDINARY)
        resp = self.client.get("/api/user/servers")
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.get_json()["can_remove_bot"])


if __name__ == "__main__":
    unittest.main()
