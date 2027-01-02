"""Comprehensive Phase 2 tests for the Backend Command Access Engine.

All tests run hermetically against temporary SQLite databases and mocked
Discord REST responses — zero live network calls and zero writes to
production or staging databases.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import discord
import io
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet

_BOOTSTRAP_TMP = tempfile.TemporaryDirectory()
_BOOT_PROD_DB = os.path.join(_BOOTSTRAP_TMP.name, "bootstrap_prod.db")
_BOOT_STAGE_DB = os.path.join(_BOOTSTRAP_TMP.name, "bootstrap_stage.db")
os.environ["DATABASE_PATH"] = _BOOT_PROD_DB
os.environ["PRODUCTION_DATABASE_PATH"] = _BOOT_PROD_DB
os.environ["STAGING_DATABASE_PATH"] = _BOOT_STAGE_DB
os.environ["NERO_ENVIRONMENT"] = "staging"
os.environ["SECRET_KEY"] = "c" * 64
os.environ["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = Fernet.generate_key().decode("ascii")
os.environ["DASHBOARD_FORCE_HTTP"] = "1"
os.environ["DASHBOARD_DEMO_LOGIN"] = "0"
os.environ["DISCORD_CLIENT_ID"] = "111111111111111111"
os.environ["DISCORD_CLIENT_SECRET"] = "super_secret_oauth_client_secret_999"
os.environ["DISCORD_REDIRECT_URI"] = "https://nero.example/auth/discord/callback"
os.environ["DISCORD_TOKEN"] = "super_secret_bot_token_888"
os.environ["OWNER_ID"] = "999999999999999999"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402
import utils.db_config as db_config  # noqa: E402

# database.py snapshots DB_PATH from utils.db_config at import. If another test
# module imported it first, the env override above is too late, and
# dashboard.app's import-time init_db() would target the real /app/data path.
# Point both at the scratch DB explicitly so import order cannot matter.
database.DB_PATH = _BOOT_PROD_DB
db_config.DB_PATH = _BOOT_PROD_DB

import dashboard.permissions as dash_perms  # noqa: E402
import dashboard.auth as dash_auth  # noqa: E402
import dashboard.oauth_vault as oauth_vault  # noqa: E402
import dashboard.app as dash_app  # noqa: E402
from dashboard.utils import discord_guild_cache  # noqa: E402
from dashboard.utils import discord_command_permissions as dcp  # noqa: E402
from utils import command_gating  # noqa: E402


APP_ID = "111111111111111111"
GUILD_A = 222222222222222222
GUILD_B = 333333333333333333
GUILD_OWNER_ID = 444444444444444444
ADMIN_USER_ID = 555555555555555555
DELEGATED_MGR_ID = 666666666666666666
REGULAR_USER_ID = 777777777777777777

ROLE_ADMIN = "800000000000000010"      # pos 20, ADMINISTRATOR
ROLE_SENIOR = "800000000000000009"     # pos 15
ROLE_MGR = "800000000000000005"        # pos 10, MANAGE_GUILD | MANAGE_ROLES
ROLE_MOD = "800000000000000003"        # pos 5, KICK_MEMBERS
ROLE_MEMBER = "800000000000000001"     # pos 2, 0
ROLE_BOT = "800000000000000000"        # pos 1 (intentionally below ROLE_MOD!)

CMD_GIVE_ID = "910000000000000001"
CMD_KICK_ID = "910000000000000002"
CMD_BALANCE_ID = "910000000000000003"
CMD_ADDCOINS_ID = "910000000000000004"
CMD_BACKUP_ID = "910000000000000005"
CMD_UNKNOWN_ID = "910000000000000006"
CMD_REPORT_CTX_ID = "910000000000000007"

USER_BEARER_SECRET = "user_step_up_bearer_token_secret_xyz123"
REFRESH_TOKEN_SECRET = "user_step_up_refresh_token_secret_abc456"


def _fake_resp(status_code: int, json_body=None, headers: dict | None = None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = dict(headers or {})
    if isinstance(json_body, Exception):
        resp.json.side_effect = json_body
    else:
        resp.json.return_value = json_body
    return resp


def _default_live_commands() -> list[dict]:
    return [
        {
            "id": CMD_GIVE_ID,
            "name": "give",
            "description": "Give coins to another member",
            "type": 1,
            "default_member_permissions": None,
            "version": "1",
        },
        {
            "id": CMD_KICK_ID,
            "name": "kick",
            "description": "Kick a member from the server",
            "type": 1,
            "default_member_permissions": "0",
            "version": "1",
        },
        {
            "id": CMD_BALANCE_ID,
            "name": "balance",
            "description": "Check coin balance",
            "type": 1,
            "default_member_permissions": "0",
            "version": "1",
        },
        {
            "id": CMD_ADDCOINS_ID,
            "name": "addcoins",
            "description": "Admin add coins",
            "type": 1,
            "default_member_permissions": "0",
            "version": "1",
        },
        {
            "id": CMD_BACKUP_ID,
            "name": "backup_now",
            "description": "Trigger immediate DB backup",
            "type": 1,
            "default_member_permissions": "0",
            "version": "1",
        },
        {
            "id": CMD_UNKNOWN_ID,
            "name": "future_unclassified_cmd",
            "description": "Newly synced command not yet classified",
            "type": 1,
            "default_member_permissions": "0",
            "version": "1",
        },
        {
            "id": CMD_REPORT_CTX_ID,
            "name": "Report Message",
            "type": 3,
            "default_member_permissions": "0",
            "version": "1",
        },
    ]


def _default_guild_roles(guild_id: int) -> list[dict]:
    return [
        {"id": str(guild_id), "name": "@everyone", "position": 0, "permissions": "0"},
        {"id": ROLE_BOT, "name": "Nero", "position": 1, "permissions": "8", "managed": True},
        {"id": ROLE_MEMBER, "name": "Member", "position": 2, "permissions": "0"},
        {"id": ROLE_MOD, "name": "Moderator", "position": 5, "permissions": str(dcp.PERM_KICK_MEMBERS)},
        {
            "id": ROLE_MGR,
            "name": "Command Manager",
            "position": 10,
            "permissions": str(dcp.PERM_MANAGE_GUILD | dcp.PERM_MANAGE_ROLES),
        },
        {"id": ROLE_SENIOR, "name": "Senior Staff", "position": 15, "permissions": "0"},
        {"id": ROLE_ADMIN, "name": "Admin", "position": 20, "permissions": str(dcp.PERM_ADMINISTRATOR)},
    ]


class _BasePhase2TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_phase2.db")
        # Snapshot every DB-path global/env var this test repoints, then restore
        # the exact previous values afterwards. addCleanup also runs on failure
        # paths. Without this, a module that snapshots DB_PATH at import (e.g.
        # utils.prestige) diverges from database.DB_PATH and its setup_module
        # initializes the wrong file when both modules share one pytest process.
        self._saved_db_state = (
            database.DB_PATH,
            db_config.DB_PATH,
            dash_perms.DB_PATH,
            dash_auth.DB_PATH,
            dash_app.DB_PATH,
            os.environ.get("DATABASE_PATH"),
        )
        self.addCleanup(self._restore_db_state)
        os.environ["DATABASE_PATH"] = self.db_path
        database.DB_PATH = self.db_path
        db_config.DB_PATH = self.db_path
        dash_perms.DB_PATH = self.db_path
        dash_auth.DB_PATH = self.db_path
        dash_app.DB_PATH = self.db_path
        dash_app.app.config["TESTING"] = True
        dash_app._rate_limit_buckets.clear()
        discord_guild_cache.clear_cache()
        dcp.reset_global_registry_refresh_limiter()
        command_gating._command_cooldowns.clear()

        dash_app.run_async(database.init_db())
        self._seed_dashboard_owners()
        # Simulated live bot publishes its actual test tree; no production DB or API.
        from utils.command_catalog import COMMAND_GROUP, publish_runtime_catalog
        public = {"streak", "rank", "level", "leaderboard", "give", "inventory", "wallet", "missions", "richest"}
        test_commands = [SimpleNamespace(name=name, description=name, default_permissions=None if name in public else discord.Permissions()) for name in COMMAND_GROUP]
        test_bot = SimpleNamespace(tree=SimpleNamespace(get_commands=lambda: test_commands))
        dash_app.run_async(publish_runtime_catalog(test_bot, self.db_path))
        self.client = dash_app.app.test_client()

    def tearDown(self) -> None:
        discord_guild_cache.clear_cache()
        dcp.reset_global_registry_refresh_limiter()
        command_gating._command_cooldowns.clear()
        self._tmp.cleanup()
        self._restore_db_state()

    def _restore_db_state(self) -> None:
        """Restore the DB-path globals/env captured in setUp (idempotent)."""
        state = getattr(self, "_saved_db_state", None)
        if state is None:
            return
        self._saved_db_state = None
        (
            database.DB_PATH,
            db_config.DB_PATH,
            dash_perms.DB_PATH,
            dash_auth.DB_PATH,
            dash_app.DB_PATH,
            previous_database_path,
        ) = state
        if previous_database_path is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = previous_database_path

    def _seed_dashboard_owners(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            for gid in (GUILD_A, GUILD_B):
                conn.execute(
                    "INSERT OR REPLACE INTO bot_guilds (guild_id, name, owner_id, synced_at) VALUES (?, 'Test Guild', ?, '2026-12-04T00:00:00Z')",
                    (gid, GUILD_OWNER_ID),
                )
                for uid in (GUILD_OWNER_ID, ADMIN_USER_ID, DELEGATED_MGR_ID):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO dashboard_users
                            (guild_id, user_id, permission_level, added_by, enabled)
                        VALUES (?, ?, 'owner', ?, 1)
                        """,
                        (gid, uid, GUILD_OWNER_ID),
                    )
            conn.commit()
        finally:
            conn.close()

    def _login_session(
        self,
        *,
        user_id: int = ADMIN_USER_ID,
        guild_id: int = GUILD_A,
        scopes: str = oauth_vault.COMMAND_PERMISSIONS_OAUTH_SCOPES,
        access_token: str = USER_BEARER_SECRET,
        refresh_token: str | None = REFRESH_TOKEN_SECRET,
        expires_in: int = 3600,
        legacy_cookie_only: bool = False,
    ) -> str:
        csrf = "csrf_phase2_token_123456"
        exp_at = time.time() + 86400
        oauth_sid = None
        if not legacy_cookie_only:
            oauth_sid = oauth_vault.store_oauth_tokens(
                user_id=user_id,
                access_token=access_token,
                refresh_token=refresh_token,
                scopes=scopes,
                expires_in=expires_in,
                session_expires_at=exp_at,
            )
        with self.client.session_transaction() as sess:
            sess["user"] = {"id": str(user_id), "username": "tester", "avatar": None}
            sess["expires_at"] = exp_at
            sess["csrf_token"] = csrf
            sess["guild_id"] = int(guild_id)
            if legacy_cookie_only:
                sess["access_token"] = "legacy_cookie_token_should_never_be_used"
            else:
                sess["oauth_session_id"] = oauth_sid
        return csrf

    def _mock_discord_router(
        self,
        *,
        commands_payload=None,
        guild_perms_payload=None,
        guild_perms_status: int = 200,
        member_roles_by_uid: dict[int, list[str]] | None = None,
        member_status_by_uid: dict[int, int] | None = None,
        guild_roles: list[dict] | None = None,
        put_handler=None,
        stateful=False,
    ):
        cmds = _default_live_commands() if commands_payload is None else commands_payload
        g_roles = _default_guild_roles(GUILD_A) if guild_roles is None else guild_roles
        m_roles = {
            GUILD_OWNER_ID: [],
            ADMIN_USER_ID: [ROLE_ADMIN],
            DELEGATED_MGR_ID: [ROLE_MGR],
            REGULAR_USER_ID: [ROLE_MEMBER],
        }
        if member_roles_by_uid:
            m_roles.update(member_roles_by_uid)
        m_status = member_status_by_uid or {}

        live_permissions = list(guild_perms_payload or [])
        recorded_gets: list[tuple[str, str]] = []
        recorded_puts: list[tuple[str, str, dict]] = []

        def fake_get(url: str, headers=None, timeout=10):
            auth_hdr = (headers or {}).get("Authorization", "")
            recorded_gets.append((url, auth_hdr))
            self.assertTrue(
                auth_hdr.startswith("Bot "),
                f"Expected Bot token on GET {url}, got {auth_hdr[:12]!r}",
            )
            if url.endswith(f"/applications/{APP_ID}/commands"):
                return _fake_resp(200, cmds)
            if url.endswith("/commands/permissions"):
                if guild_perms_status == 404:
                    return _fake_resp(404, {"code": 10066, "message": "Unknown Application Command Permissions"})
                return _fake_resp(
                    guild_perms_status,
                    live_permissions if stateful else ([] if guild_perms_payload is None else guild_perms_payload),
                )
            for gid in (GUILD_A, GUILD_B):
                if url == f"{dcp.DISCORD_API}/guilds/{gid}":
                    return _fake_resp(
                        200,
                        {
                            "id": str(gid),
                            "owner_id": str(GUILD_OWNER_ID),
                            "roles": g_roles if gid == GUILD_A else _default_guild_roles(GUILD_B),
                        },
                    )
                prefix = f"{dcp.DISCORD_API}/guilds/{gid}/members/"
                if url.startswith(prefix):
                    uid = int(url[len(prefix):])
                    st = m_status.get(uid, 200)
                    if st == 404:
                        return _fake_resp(404, {"code": 10007, "message": "Unknown Member"})
                    return _fake_resp(200, {"user": {"id": str(uid)}, "roles": m_roles.get(uid, [])})
            raise AssertionError(f"Unexpected GET URL: {url}")

        def fake_put(url: str, headers=None, json=None, timeout=10):
            auth_hdr = (headers or {}).get("Authorization", "")
            recorded_puts.append((url, auth_hdr, json))
            self.assertTrue(
                auth_hdr.startswith("Bearer "),
                f"Expected user Bearer token on PUT {url}",
            )
            self.assertNotEqual(
                url,
                f"{dcp.DISCORD_API}/applications/{APP_ID}/guilds/{GUILD_A}/commands/permissions",
                "Bulk guild command overwrite endpoint is strictly forbidden!",
            )
            if put_handler is not None:
                return put_handler(url, headers, json)
            cid = url.split("/commands/")[1].split("/permissions")[0]
            gid_in_url = url.split("/guilds/")[1].split("/commands/")[0]
            if stateful:
                live_permissions[:] = [p for p in live_permissions if p['id'] != cid]
                live_permissions.append({'id':cid,'application_id':APP_ID,'guild_id':gid_in_url,'permissions':json['permissions']})
            return _fake_resp(
                200,
                {
                    "id": cid,
                    "application_id": APP_ID,
                    "guild_id": gid_in_url,
                    "permissions": json["permissions"],
                },
            )

        return fake_get, fake_put, recorded_gets, recorded_puts


class EligibilityMatrixAuditTests(unittest.TestCase):
    """Verify the classification matrix matches live AST/decorator declarations across the repo."""

    def test_matrix_matches_all_live_slash_commands_in_repo(self) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        files = [os.path.join(repo_root, "main.py")]
        cogs_dir = os.path.join(repo_root, "cogs")
        for fn in sorted(os.listdir(cogs_dir)):
            if fn.endswith(".py") and fn != "__init__.py":
                files.append(os.path.join(cogs_dir, fn))

        live_slash: dict[str, dict] = {}
        context_menus: set[str] = set()
        prefix_cmds: set[str] = set()

        for fp in files:
            with open(fp, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=fp)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Attribute) and func.attr == "ContextMenu":
                        for kw in node.keywords:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                                context_menus.add(str(kw.value.value))
                if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                    continue
                is_slash = False
                has_perms: dict[str, bool] = {}
                for dec in node.decorator_list:
                    if not isinstance(dec, ast.Call):
                        continue
                    f = dec.func
                    dec_str = ast.unparse(f)
                    if dec_str.endswith(("app_commands.command", "tree.command")):
                        is_slash = True
                        cmd_name = node.name
                        for kw in dec.keywords:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                                cmd_name = str(kw.value.value)
                    elif dec_str.endswith("checks.has_permissions"):
                        for kw in dec.keywords:
                            if kw.arg and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                                has_perms[kw.arg] = True
                    elif dec_str.endswith(("commands.command", "bot.command")):
                        p_name = node.name
                        for kw in dec.keywords:
                            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                                p_name = str(kw.value.value)
                        prefix_cmds.add(p_name)

                if is_slash:
                    live_slash[cmd_name] = {"perms": has_perms, "file": os.path.basename(fp)}

        # Set equality below is the real assertion; the count is only a
        # tripwire. 97 = the audited matrix after /boost_warnchannel was added.
        self.assertEqual(len(live_slash), 97)
        self.assertIn("Report Message", context_menus)
        self.assertTrue({"afk", "sync", "reload"}.issubset(prefix_cmds))

        matrix_all = (
            set(dcp.CATEGORY_A_EXCLUDED)
            | set(dcp.CATEGORY_B_ADMIN_LOCKED)
            | set(dcp.CATEGORY_C_REQUIRED_PERMISSIONS.keys())
            | set(dcp.CATEGORY_D_CAVEATS.keys())
            | set(dcp.CATEGORY_E_DELEGABLE)
        )
        self.assertEqual(set(live_slash.keys()), matrix_all)
        from utils.command_catalog import COMMAND_GROUP
        self.assertEqual(set(COMMAND_GROUP), matrix_all, "Every audited live slash needs exactly one functional group")

        # Every live command with @has_permissions(administrator=True) must be in Category B.
        live_admin = {k for k, v in live_slash.items() if v["perms"].get("administrator")}
        self.assertEqual(live_admin, set(dcp.CATEGORY_B_ADMIN_LOCKED))
        self.assertEqual(len(live_admin), 44)

        # Every live command with non-admin @has_permissions(...) must be in Category C with exact flags.
        for cname, info in live_slash.items():
            non_admin_flags = tuple(sorted(k for k in info["perms"] if k != "administrator"))
            if non_admin_flags:
                self.assertIn(cname, dcp.CATEGORY_C_REQUIRED_PERMISSIONS)
                self.assertEqual(
                    tuple(sorted(dcp.CATEGORY_C_REQUIRED_PERMISSIONS[cname])),
                    non_admin_flags,
                )

    def test_unknown_and_non_slash_commands_fail_closed(self) -> None:
        unknown = dcp.classify_slash_command("brand_new_unclassified_cmd")
        self.assertEqual(unknown["category"], "U")
        self.assertFalse(unknown["configurable"])
        self.assertEqual(unknown["allowed_modes"], [])

        for bad in ("afk", "daily", "shop", "Report Message"):
            meta = dcp.classify_slash_command(bad)
            self.assertFalse(meta["configurable"])

        ctx_meta = dcp.classify_slash_command("give", command_type=3)
        self.assertFalse(ctx_meta["configurable"])


class DatabaseSchemaAndPayloadTests(_BasePhase2TestCase):
    def test_schema_constraints_and_environment_isolation(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            # Invalid access_mode rejected by SQLite CHECK constraint
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO command_access_policies
                        (guild_id, command_name, discord_command_id, access_mode,
                         role_ids_json, updated_by, updated_at)
                    VALUES (?, 'give', '123', 'invalid_mode', '[]', 1, '2026-12-04T00:00:00Z')
                    """,
                    (GUILD_A,),
                )
        finally:
            conn.close()

        # Verify NERO_ENVIRONMENT staging vs production DB isolation remains intact
        import subprocess
        env_stage = dict(
            os.environ,
            NERO_ENVIRONMENT="staging",
            STAGING_DATABASE_PATH=os.path.join(self._tmp.name, "stage_check.db"),
            DATABASE_PATH=os.path.join(self._tmp.name, "prod_check.db"),
        )
        out = subprocess.check_output(
            [sys.executable, "-c", "import utils.db_config as c; print(c.DB_PATH)"],
            env=env_stage,
            text=True,
        ).strip()
        self.assertTrue(out.endswith("stage_check.db"))

    def test_payload_mapping_and_validation_boundaries(self) -> None:
        # everyone
        mode, rids = dcp.validate_policy_request(GUILD_A, "everyone", None)
        self.assertEqual(
            dcp.build_discord_permissions_list(GUILD_A, mode, rids),
            [{"id": str(GUILD_A), "type": 1, "permission": True}],
        )

        # administrators
        mode, rids = dcp.validate_policy_request(GUILD_A, "administrators", [])
        self.assertEqual(
            dcp.build_discord_permissions_list(GUILD_A, mode, rids),
            [{"id": str(GUILD_A), "type": 1, "permission": False}],
        )

        # roles: 1 role & 99 roles (100 total overwrites = exact Discord cap)
        ninety_nine = [str(810000000000000000 + i) for i in range(99)]
        mode, rids = dcp.validate_policy_request(GUILD_A, "roles", ninety_nine)
        built = dcp.build_discord_permissions_list(GUILD_A, mode, rids)
        self.assertEqual(len(built), 100)
        self.assertEqual(built[0], {"id": str(GUILD_A), "type": 1, "permission": False})
        self.assertEqual(built[1], {"id": ninety_nine[0], "type": 1, "permission": True})

        # >99 roles rejected
        hundred = [str(810000000000000000 + i) for i in range(100)]
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx:
            dcp.validate_policy_request(GUILD_A, "roles", hundred)
        self.assertEqual(ctx.exception.code, "too_many_roles")

        # 0 roles rejected
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx:
            dcp.validate_policy_request(GUILD_A, "roles", [])
        self.assertEqual(ctx.exception.code, "empty_role_ids")

        # @everyone in role_ids rejected
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx:
            dcp.validate_policy_request(GUILD_A, "roles", [str(GUILD_A)])
        self.assertEqual(ctx.exception.code, "everyone_role_forbidden")

        # duplicate role IDs rejected
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx:
            dcp.validate_policy_request(GUILD_A, "roles", [ROLE_MOD, ROLE_MOD])
        self.assertEqual(ctx.exception.code, "duplicate_role_ids")

        # malformed role IDs rejected (never silently dropped)
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx:
            dcp.validate_policy_request(GUILD_A, "roles", [ROLE_MOD, "not_a_snowflake"])
        self.assertEqual(ctx.exception.code, "invalid_role_ids")

        # non-empty role_ids on everyone/administrators rejected
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx:
            dcp.validate_policy_request(GUILD_A, "everyone", [ROLE_MOD])
        self.assertEqual(ctx.exception.code, "unexpected_role_ids")


class ApiEndpointsAndDiscordPreflightTests(_BasePhase2TestCase):
    def test_get_commands_access_excludes_context_menu_and_never_leaks_secrets(self) -> None:
        self._login_session(user_id=ADMIN_USER_ID)
        fake_get, fake_put, _, _ = self._mock_discord_router(guild_perms_status=404)
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            resp = self.client.get("/api/commands/access")

        self.assertEqual(resp.status_code, 200)
        raw_text = resp.get_data(as_text=True)
        for secret in (
            USER_BEARER_SECRET,
            REFRESH_TOKEN_SECRET,
            os.environ["DISCORD_TOKEN"],
            os.environ["DISCORD_CLIENT_SECRET"],
            os.environ["DASHBOARD_TOKEN_ENCRYPTION_KEYS"],
        ):
            self.assertNotIn(secret, raw_text)

        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertTrue(body["step_up_oauth_available"])
        by_name = {c["command_name"]: c for c in body["commands"]}
        self.assertNotIn("Report Message", by_name)
        self.assertEqual(by_name["give"]["category"], "E")
        self.assertTrue(by_name["give"]["configurable"])
        self.assertEqual(by_name["kick"]["category"], "C")
        self.assertEqual(by_name["kick"]["required_discord_permissions"][0]["flag"], "kick_members")
        self.assertEqual(by_name["balance"]["category"], "D")
        self.assertTrue(by_name["balance"]["caveats"])
        self.assertEqual(by_name["addcoins"]["category"], "B")
        self.assertFalse(by_name["addcoins"]["configurable"])
        self.assertEqual(by_name["backup_now"]["category"], "A")
        self.assertFalse(by_name["backup_now"]["configurable"])
        self.assertEqual(by_name["future_unclassified_cmd"]["category"], "U")
        self.assertFalse(by_name["future_unclassified_cmd"]["configurable"])

    def test_post_blocks_excluded_admin_locked_non_slash_and_unclassified(self) -> None:
        csrf = self._login_session(user_id=ADMIN_USER_ID)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}
        fake_get, fake_put, _, recorded_puts = self._mock_discord_router()

        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            r_a = self.client.post("/api/commands/access/backup_now", json={"mode": "everyone"}, headers=headers)
            self.assertEqual(r_a.status_code, 403)
            self.assertEqual(r_a.get_json()["code"], "command_excluded")

            r_b = self.client.post("/api/commands/access/addcoins", json={"mode": "roles", "role_ids": [ROLE_MOD]}, headers=headers)
            self.assertEqual(r_b.status_code, 403)
            self.assertEqual(r_b.get_json()["code"], "command_admin_locked")

            for bad in ("afk", "daily", "shop", "Report Message"):
                r_x = self.client.post(f"/api/commands/access/{bad}", json={"mode": "everyone"}, headers=headers)
                self.assertEqual(r_x.status_code, 400)
                self.assertEqual(r_x.get_json()["code"], "unsupported_command_type")

            r_u = self.client.post(
                "/api/commands/access/future_unclassified_cmd",
                json={"mode": "everyone"},
                headers=headers,
            )
            self.assertEqual(r_u.status_code, 403)
            self.assertEqual(r_u.get_json()["code"], "command_unclassified")

        self.assertEqual(len(recorded_puts), 0)

    def test_post_applies_roles_and_verifies_bot_role_independence_and_multi_guild_isolation(self) -> None:
        # Notice ROLE_BOT is at position=1 (BELOW ROLE_MOD at position=5), while ADMIN_USER_ID
        # is at position=20. Because hierarchy is checked against the Discord USER and NOT the bot,
        # delegating /kick to ROLE_MOD succeeds!
        csrf_a = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        fake_get, fake_put, _, recorded_puts = self._mock_discord_router()

        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            resp = self.client.post(
                "/api/commands/access/kick",
                json={"mode": "roles", "role_ids": [ROLE_MOD]},
                headers={"X-CSRF-Token": csrf_a, "X-Guild-ID": str(GUILD_A)},
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(recorded_puts), 1)
        put_url, put_auth, put_body = recorded_puts[0]
        self.assertEqual(
            put_url,
            f"{dcp.DISCORD_API}/applications/{APP_ID}/guilds/{GUILD_A}/commands/{CMD_KICK_ID}/permissions",
        )
        self.assertEqual(put_auth, f"Bearer {USER_BEARER_SECRET}")
        self.assertEqual(
            put_body,
            {
                "permissions": [
                    {"id": str(GUILD_A), "type": 1, "permission": False},
                    {"id": ROLE_MOD, "type": 1, "permission": True},
                ]
            },
        )

        # Verify SQLite row exists ONLY for GUILD_A, untouched in GUILD_B.
        conn = sqlite3.connect(self.db_path)
        try:
            row_a = conn.execute(
                "SELECT access_mode, role_ids_json, discord_command_id FROM command_access_policies WHERE guild_id=? AND command_name='kick'",
                (GUILD_A,),
            ).fetchone()
            row_b = conn.execute(
                "SELECT access_mode FROM command_access_policies WHERE guild_id=? AND command_name='kick'",
                (GUILD_B,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row_a, ("roles", json.dumps([ROLE_MOD]), CMD_KICK_ID))
        self.assertIsNone(row_b)

    def test_app_level_conflict_vs_inherited_restrictions_and_confirm_replace(self) -> None:
        csrf = self._login_session(user_id=ADMIN_USER_ID)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}

        # Case 1: App-level role grant on ROLE_MEMBER blocks restricting /give to ROLE_MOD (409)
        guild_perms_conflict = [
            {
                "id": APP_ID,
                "application_id": APP_ID,
                "guild_id": str(GUILD_A),
                "permissions": [
                    {"id": ROLE_MEMBER, "type": 1, "permission": True},
                    {"id": "799999999999999999", "type": 2, "permission": True},
                ],
            }
        ]
        fake_get, fake_put, _, recorded_puts = self._mock_discord_router(
            guild_perms_payload=guild_perms_conflict
        )
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            r_conf = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD]},
                headers=headers,
            )
        self.assertEqual(r_conf.status_code, 409)
        c_json = r_conf.get_json()
        self.assertEqual(c_json["code"], "app_level_conflict")
        self.assertEqual(c_json["conflicting_role_ids"], [ROLE_MEMBER])
        self.assertEqual(c_json["conflicting_user_ids"], ["799999999999999999"])
        self.assertEqual(len(recorded_puts), 0)

        # Case 2: App-level narrowing channel restriction does NOT block PUT, and surfaces inherited_restrictions;
        #         existing command-level user override requires confirm_replace=True!
        all_ch_sentinel = str(GUILD_A - 1)
        guild_perms_narrow_and_user_ov = [
            {
                "id": APP_ID,
                "application_id": APP_ID,
                "guild_id": str(GUILD_A),
                "permissions": [
                    {"id": all_ch_sentinel, "type": 3, "permission": False},
                    {"id": "850000000000000001", "type": 3, "permission": True},
                ],
            },
            {
                "id": CMD_GIVE_ID,
                "application_id": APP_ID,
                "guild_id": str(GUILD_A),
                "permissions": [
                    {"id": str(REGULAR_USER_ID), "type": 2, "permission": True},
                ],
            },
        ]
        fake_get2, fake_put2, _, recorded_puts2 = self._mock_discord_router(
            guild_perms_payload=guild_perms_narrow_and_user_ov
        )
        with patch.object(dcp._req, "get", side_effect=fake_get2), patch.object(
            dcp._req, "put", side_effect=fake_put2
        ):
            # Without confirm_replace -> 409 confirm_replace_required
            r_need_confirm = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD]},
                headers=headers,
            )
            self.assertEqual(r_need_confirm.status_code, 409)
            self.assertEqual(r_need_confirm.get_json()["code"], "confirm_replace_required")
            self.assertEqual(len(recorded_puts2), 0)

            # With confirm_replace=True -> 200 and surfaces inherited_restrictions!
            r_ok = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD], "confirm_replace": True},
                headers=headers,
            )
        self.assertEqual(r_ok.status_code, 200)
        ok_body = r_ok.get_json()
        self.assertTrue(ok_body["has_inherited_restrictions"])
        self.assertFalse(ok_body["effective_access_unconditional"])
        self.assertEqual(len(ok_body["inherited_restrictions"]), 2)
        self.assertEqual(len(recorded_puts2), 1)

    def test_authorization_hierarchy_add_remove_membership_and_command_usability(self) -> None:
        # 1. Missing CSRF, missing X-Guild-ID, mismatched X-Guild-ID
        csrf = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        self.assertEqual(
            self.client.post("/api/commands/access/give", json={"mode": "everyone"}).status_code,
            403,
        )
        r_no_gid = self.client.post(
            "/api/commands/access/give",
            json={"mode": "everyone"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_no_gid.status_code, 400)
        self.assertEqual(r_no_gid.get_json()["code"], "MISSING_GUILD_CONTEXT")

        r_mismatch = self.client.post(
            "/api/commands/access/give",
            json={"mode": "everyone"},
            headers={"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_B)},
        )
        self.assertEqual(r_mismatch.status_code, 409)

        # 2. Dashboard LEVEL_OWNER who left the Discord guild -> 403 discord_not_guild_member
        fake_get_left, fake_put_left, _, puts_left = self._mock_discord_router(
            member_status_by_uid={ADMIN_USER_ID: 404}
        )
        with patch.object(dcp._req, "get", side_effect=fake_get_left), patch.object(
            dcp._req, "put", side_effect=fake_put_left
        ):
            r_left = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers={"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)},
            )
        self.assertEqual(r_left.status_code, 403)
        self.assertEqual(r_left.get_json()["code"], "discord_not_guild_member")
        self.assertEqual(len(puts_left), 0)

        # 3. Delegated Manager (pos=10, Manage Guild + Manage Roles, NOT Admin):
        #    a) Cannot modify /kick (default_member_permissions="0") when not currently usable -> 403
        csrf_mgr = self._login_session(user_id=DELEGATED_MGR_ID, guild_id=GUILD_A)
        hdr_mgr = {"X-CSRF-Token": csrf_mgr, "X-Guild-ID": str(GUILD_A)}
        fg, fp, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(dcp._req, "put", side_effect=fp):
            r_unusable = self.client.post(
                "/api/commands/access/kick",
                json={"mode": "roles", "role_ids": [ROLE_MOD]},
                headers=hdr_mgr,
            )
        self.assertEqual(r_unusable.status_code, 403)
        self.assertEqual(r_unusable.get_json()["code"], "command_not_usable_by_actor")

        #    b) On /give (default_member_permissions=None, usable!), cannot ADD ROLE_SENIOR (pos=15 > 10)
        #       or peer ROLE_MGR (pos=10 == 10) -> 403 role_hierarchy_violation
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(dcp._req, "put", side_effect=fp):
            r_add_high = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_SENIOR]},
                headers=hdr_mgr,
            )
            r_add_self = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MGR]},
                headers=hdr_mgr,
            )
        self.assertEqual(r_add_high.status_code, 403)
        self.assertEqual(r_add_high.get_json()["code"], "role_hierarchy_violation")
        self.assertEqual(r_add_self.status_code, 403)
        self.assertEqual(r_add_self.get_json()["code"], "role_hierarchy_violation")

        #    c) Cannot REMOVE existing ROLE_SENIOR (pos=15) by switching /give to everyone!
        fg_rem, fp_rem, _, _ = self._mock_discord_router(
            guild_perms_payload=[
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [
                        {"id": str(GUILD_A), "type": 1, "permission": False},
                        {"id": ROLE_MGR, "type": 1, "permission": True},
                        {"id": ROLE_SENIOR, "type": 1, "permission": True},
                    ],
                }
            ]
        )
        with patch.object(dcp._req, "get", side_effect=fg_rem), patch.object(
            dcp._req, "put", side_effect=fp_rem
        ):
            r_rem_high = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers=hdr_mgr,
            )
        self.assertEqual(r_rem_high.status_code, 403)
        self.assertEqual(r_rem_high.get_json()["code"], "role_hierarchy_violation")
        self.assertIn(ROLE_SENIOR, r_rem_high.get_json()["violating_role_ids"])

        #    d) Guild Owner (even with roles=[]) bypasses role hierarchy and CAN manage ROLE_ADMIN (pos=20)!
        csrf_owner = self._login_session(user_id=GUILD_OWNER_ID, guild_id=GUILD_A)
        with patch.object(dcp._req, "get", side_effect=fg_rem), patch.object(
            dcp._req, "put", side_effect=fp_rem
        ):
            r_owner_ok = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_ADMIN]},
                headers={"X-CSRF-Token": csrf_owner, "X-Guild-ID": str(GUILD_A)},
            )
        self.assertEqual(r_owner_ok.status_code, 200)

    def test_oauth_step_up_scope_auto_refresh_and_revoked_reauth(self) -> None:
        fg, fp, _, puts = self._mock_discord_router()

        # 1. Standard login scope (missing applications.commands.permissions.update) -> 403
        csrf_basic = self._login_session(
            user_id=ADMIN_USER_ID,
            scopes=oauth_vault.DEFAULT_OAUTH_SCOPES,
        )
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(dcp._req, "put", side_effect=fp):
            r_scope = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers={"X-CSRF-Token": csrf_basic, "X-Guild-ID": str(GUILD_A)},
            )
        self.assertEqual(r_scope.status_code, 403)
        self.assertEqual(r_scope.get_json()["code"], "oauth_step_up_required")
        self.assertEqual(len(puts), 0)

        # 2. Legacy cookie-only session -> 403 (never uses session["access_token"]!)
        csrf_leg = self._login_session(user_id=ADMIN_USER_ID, legacy_cookie_only=True)
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(dcp._req, "put", side_effect=fp):
            r_leg = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers={"X-CSRF-Token": csrf_leg, "X-Guild-ID": str(GUILD_A)},
            )
        self.assertEqual(r_leg.status_code, 403)
        self.assertEqual(r_leg.get_json()["code"], "oauth_step_up_required")

        # 3. Expired access token refreshed automatically before PUT!
        csrf_exp = self._login_session(user_id=ADMIN_USER_ID, expires_in=5)
        rotated_token = "freshly_rotated_user_bearer_token_777"
        mock_refresh_resp = _fake_resp(
            200,
            {
                "access_token": rotated_token,
                "refresh_token": "rotated_refresh_token_777",
                "scope": oauth_vault.COMMAND_PERMISSIONS_OAUTH_SCOPES,
                "expires_in": 3600,
            },
        )
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(
            dcp._req, "put", side_effect=fp
        ), patch.object(oauth_vault.requests, "post", return_value=mock_refresh_resp):
            r_ref = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers={"X-CSRF-Token": csrf_exp, "X-Guild-ID": str(GUILD_A)},
            )
        self.assertEqual(r_ref.status_code, 200)
        self.assertEqual(puts[-1][1], f"Bearer {rotated_token}")

        # 4. Revoked refresh token -> 401 oauth_reauth_required
        csrf_rev = self._login_session(user_id=ADMIN_USER_ID, expires_in=5)
        mock_revoked = _fake_resp(400, {"error": "invalid_grant"})
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(
            dcp._req, "put", side_effect=fp
        ), patch.object(oauth_vault.requests, "post", return_value=mock_revoked):
            r_rev = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers={"X-CSRF-Token": csrf_rev, "X-Guild-ID": str(GUILD_A)},
            )
        self.assertEqual(r_rev.status_code, 401)
        self.assertEqual(r_rev.get_json()["code"], "oauth_reauth_required")

    def test_error_handling_10063_429_mismatch_compensation_and_orphan_preservation(self) -> None:
        csrf = self._login_session(user_id=ADMIN_USER_ID)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}

        # 1. HTTP 429 on PUT -> returns 429 with Retry-After header + JSON retry_after, zero sleep, no DB write
        fg, fp_429, _, _ = self._mock_discord_router(
            put_handler=lambda url, h, j: _fake_resp(
                429, {"message": "You are being rate limited.", "retry_after": 3.4}, {"Retry-After": "4"}
            )
        )
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(
            dcp._req, "put", side_effect=fp_429
        ), patch("time.sleep", side_effect=AssertionError("Must never sleep on 429!")):
            r_429 = self.client.post("/api/commands/access/give", json={"mode": "everyone"}, headers=headers)
        self.assertEqual(r_429.status_code, 429)
        self.assertEqual(r_429.headers.get("Retry-After"), "4")
        self.assertAlmostEqual(r_429.get_json()["retry_after"], 3.4)

        # 2. HTTP 404/10063 on PUT -> refreshes command registry cache immediately, returns 404, no DB write
        fg_10063, fp_10063, gets_10063, _ = self._mock_discord_router(
            put_handler=lambda url, h, j: _fake_resp(
                404, {"code": 10063, "message": "Unknown Application Command"}
            )
        )
        with patch.object(dcp._req, "get", side_effect=fg_10063), patch.object(
            dcp._req, "put", side_effect=fp_10063
        ):
            r_10063 = self.client.post("/api/commands/access/give", json={"mode": "everyone"}, headers=headers)
        self.assertEqual(r_10063.status_code, 404)
        self.assertTrue(r_10063.get_json()["registry_refreshed"])
        # Even though /commands was already warm in cache from step 1, 10063 forced an immediate live refresh GET!
        cmd_gets = [u for u, _ in gets_10063 if u.endswith(f"/applications/{APP_ID}/commands")]
        self.assertGreaterEqual(len(cmd_gets), 1)

        # 3. Verification mismatch on PUT HTTP 200 -> re-reads live state, returns 502, NEVER persists!
        fg_mis, fp_mis, _, _ = self._mock_discord_router(
            put_handler=lambda url, h, j: _fake_resp(
                200,
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [{"id": str(GUILD_A), "type": 1, "permission": False}],  # wrong!
                },
            )
        )
        with patch.object(dcp._req, "get", side_effect=fg_mis), patch.object(
            dcp._req, "put", side_effect=fp_mis
        ):
            r_mis = self.client.post("/api/commands/access/give", json={"mode": "everyone"}, headers=headers)
        self.assertEqual(r_mis.status_code, 502)
        self.assertEqual(r_mis.get_json()["code"], "discord_verification_mismatch")

        conn = sqlite3.connect(self.db_path)
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM command_access_policies").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cnt, 0)

        # 4. SQLite write failure AFTER PUT succeeds -> compensates Discord permissions back to prior state!
        prior_perms = [{"id": str(GUILD_A), "type": 1, "permission": False}]
        fg_comp, fp_comp, _, puts_comp = self._mock_discord_router(
            stateful=True,
            guild_perms_payload=[
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": prior_perms,
                }
            ]
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), patch.object(
            dcp._req, "get", side_effect=fg_comp
        ), patch.object(
            dcp._req, "put", side_effect=fp_comp
        ), patch.object(
            dash_app, "_upsert_command_access_policy_db", side_effect=sqlite3.OperationalError("disk full")
        ):
            r_comp = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD]},
                headers=headers,
            )
        self.assertEqual(r_comp.status_code, 500)
        comp_body = r_comp.get_json()
        self.assertEqual(comp_body["code"], "persistence_failed_compensated")
        self.assertTrue(comp_body["compensated"])
        self.assertEqual(len(puts_comp), 2)
        # Second PUT restored prior_perms!
        self.assertEqual(puts_comp[1][2], {"permissions": prior_perms})
        self.assertNotIn(USER_BEARER_SECRET, buf.getvalue())

        # 5. SQLite failure + compensation failure -> structured partial failure, sanitized logs
        call_idx = {"n": 0}

        def put_ok_then_fail(url, h, j):
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                return _fake_resp(
                    200,
                    {"id": CMD_GIVE_ID, "application_id": APP_ID, "guild_id": str(GUILD_A), "permissions": j["permissions"]},
                )
            return _fake_resp(500, {"message": "Internal Discord outage"})

        fg_u, fp_u, _, _ = self._mock_discord_router(put_handler=put_ok_then_fail)
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2), patch.object(
            dcp._req, "get", side_effect=fg_u
        ), patch.object(
            dcp._req, "put", side_effect=fp_u
        ), patch.object(
            dash_app, "_upsert_command_access_policy_db", side_effect=sqlite3.OperationalError("io err")
        ):
            r_uncomp = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers=headers,
            )
        self.assertEqual(r_uncomp.status_code, 500)
        u_json = r_uncomp.get_json()
        self.assertEqual(u_json["code"], "persistence_failed_uncompensated")
        self.assertFalse(u_json["compensated"])
        self.assertTrue(u_json["partial_failure"])
        self.assertNotIn(USER_BEARER_SECRET, buf2.getvalue())

        # 6. Command rename, deletion, and re-registration detection without deleting stored rows
        conn = sqlite3.connect(self.db_path)
        try:
            # Stored under old name 'old_give_name' with CMD_GIVE_ID -> detected as renamed to 'give'!
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                VALUES (?, 'old_give_name', ?, 'everyone', '[]', ?, '2026-12-04T00:00:00Z')
                """,
                (GUILD_A, CMD_GIVE_ID, ADMIN_USER_ID),
            )
            # Stored for deleted command 'vanished_cmd' -> preserved as command_deleted_or_unavailable!
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                VALUES (?, 'vanished_cmd', '999999999999999000', 'administrators', '[]', ?, '2026-12-04T00:00:00Z')
                """,
                (GUILD_A, ADMIN_USER_ID),
            )
            # Stored for 'kick' with old command ID -> detected as command_re_registered!
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                VALUES (?, 'kick', '910000000000000999', 'administrators', '[]', ?, '2026-12-04T00:00:00Z')
                """,
                (GUILD_A, ADMIN_USER_ID),
            )
            conn.commit()
        finally:
            conn.close()

        fg_sync, fp_sync, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fg_sync), patch.object(
            dcp._req, "put", side_effect=fp_sync
        ):
            r_list = self.client.get("/api/commands/access?refresh=1")
        self.assertEqual(r_list.status_code, 200)
        l_body = r_list.get_json()
        kick_entry = next(c for c in l_body["commands"] if c["command_name"] == "kick")
        self.assertEqual(kick_entry["sync_status"], "command_re_registered")

        orphans = {o["command_name"]: o for o in l_body["orphaned_policies"]}
        self.assertEqual(orphans["old_give_name"]["sync_status"], "command_renamed")
        self.assertEqual(orphans["old_give_name"]["renamed_to"], "give")
        self.assertEqual(orphans["vanished_cmd"]["sync_status"], "command_deleted_or_unavailable")

        # Confirm neither row was deleted from SQLite!
        conn = sqlite3.connect(self.db_path)
        try:
            remaining = conn.execute("SELECT COUNT(*) FROM command_access_policies WHERE guild_id=?", (GUILD_A,)).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(remaining, 3)

    def test_deleted_role_network_timeout_5xx_and_non_owner_rejected(self) -> None:
        # 1. Unauthenticated -> 401
        r_unauth = self.client.get("/api/commands/access")
        self.assertEqual(r_unauth.status_code, 401)

        # 2. Non-owner Dashboard user (moderator) -> 403
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO dashboard_users
                    (guild_id, user_id, permission_level, added_by, enabled)
                VALUES (?, ?, 'moderator', ?, 1)
                """,
                (GUILD_A, REGULAR_USER_ID, GUILD_OWNER_ID),
            )
            conn.commit()
        finally:
            conn.close()

        csrf_mod = self._login_session(user_id=REGULAR_USER_ID, guild_id=GUILD_A)
        self.assertEqual(self.client.get("/api/commands/access").status_code, 403)
        self.assertEqual(
            self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers={"X-CSRF-Token": csrf_mod, "X-Guild-ID": str(GUILD_A)},
            ).status_code,
            403,
        )

        # 3. Deleted / nonexistent role on live Discord guild -> 400 deleted_or_unknown_role
        csrf = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}
        fg, fp, _, puts = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(dcp._req, "put", side_effect=fp):
            r_del = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": ["899999999999999999"]},
                headers=headers,
            )
        self.assertEqual(r_del.status_code, 400)
        self.assertEqual(r_del.get_json()["code"], "deleted_or_unknown_role")
        self.assertEqual(len(puts), 0)

        # 4. Network timeout & 503 on PUT -> 502 without SQLite persistence
        fg_t, fp_t, _, _ = self._mock_discord_router(
            put_handler=lambda url, h, j: (_ for _ in ()).throw(dcp._req.Timeout("timed out"))
        )
        with patch.object(dcp._req, "get", side_effect=fg_t), patch.object(dcp._req, "put", side_effect=fp_t):
            r_timeout = self.client.post("/api/commands/access/give", json={"mode": "everyone"}, headers=headers)
        self.assertEqual(r_timeout.status_code, 502)
        self.assertEqual(r_timeout.get_json()["code"], "discord_network_error")

        fg_503, fp_503, _, _ = self._mock_discord_router(
            put_handler=lambda url, h, j: _fake_resp(503, {"message": "Upstream unavailable"})
        )
        with patch.object(dcp._req, "get", side_effect=fg_503), patch.object(dcp._req, "put", side_effect=fp_503):
            r_503 = self.client.post("/api/commands/access/give", json={"mode": "everyone"}, headers=headers)
        self.assertEqual(r_503.status_code, 502)
        self.assertEqual(r_503.get_json()["code"], "discord_put_failed")


class RuntimeSlashAndAliasParityTests(_BasePhase2TestCase):
    """Verify identical runtime enforcement across NeroCommandTree and CommandAliases."""

    def _make_member(self, uid: int, role_ids: list[int], *, is_admin: bool = False):
        roles = [SimpleNamespace(id=int(rid), permissions=SimpleNamespace(administrator=False)) for rid in role_ids]
        return SimpleNamespace(
            id=int(uid),
            roles=roles,
            guild_permissions=SimpleNamespace(administrator=is_admin, kick_members=False),
        )

    def _run_both_gates(self, command_name: str, member, *, channel_id: int = 1001, guild_id: int = GUILD_A):
        from main import NeroCommandTree
        from cogs.command_aliases import AliasGateError, CommandAliases
        import discord
        from discord.ext import commands

        async def _exec():
            intents = discord.Intents.none()
            bot = commands.Bot(command_prefix="!", intents=intents, tree_cls=NeroCommandTree)
            try:
                guild_ns = SimpleNamespace(
                    id=guild_id,
                    owner_id=GUILD_OWNER_ID,
                    unavailable=False,
                    roles=[1],
                )
                bot._connection._guilds[guild_id] = guild_ns
                itx = SimpleNamespace(
                    id=int(time.time() * 1_000_000) & 0x7FFFFFFFFFFFFFFF,
                    type=discord.InteractionType.application_command,
                    client=bot,
                    guild_id=guild_id,
                    guild=guild_ns,
                    _integration_owners={0: guild_id},
                    user=member,
                    channel_id=channel_id,
                    permissions=member.guild_permissions,
                    command=SimpleNamespace(qualified_name=command_name, name=command_name),
                    response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
                    followup=SimpleNamespace(send=AsyncMock()),
                )
                slash_ok = await bot.tree.interaction_check(itx)

                cog = object.__new__(CommandAliases)
                gate_fn = cog._make_gate(command_name)
                ctx = SimpleNamespace(
                    bot=bot,
                    guild=guild_ns,
                    author=member,
                    channel=SimpleNamespace(id=channel_id),
                )
                try:
                    alias_ok = await gate_fn(ctx)
                except AliasGateError:
                    alias_ok = False
                return slash_ok, alias_ok
            finally:
                await bot.close()

        return dash_app.run_async(_exec())

    def test_modes_admin_passthrough_legacy_precedence_and_malformed_fail_closed(self) -> None:
        mod_rid = int(ROLE_MOD)
        legacy_rid = int(ROLE_MEMBER)
        banned_rid = 800000000000000099

        reg_member = self._make_member(REGULAR_USER_ID, [legacy_rid], is_admin=False)
        mod_member = self._make_member(777777777777777778, [mod_rid], is_admin=False)
        discord_admin = self._make_member(ADMIN_USER_ID, [], is_admin=True)
        guild_owner = self._make_member(GUILD_OWNER_ID, [], is_admin=False)
        # Dashboard LEVEL_OWNER (DELEGATED_MGR_ID is seeded in dashboard_users as 'owner'!)
        # who is NOT a Discord Administrator must NOT bypass runtime administrators/roles!
        dash_owner_non_admin = self._make_member(DELEGATED_MGR_ID, [], is_admin=False)

        conn = sqlite3.connect(self.db_path)
        try:
            # Seed legacy command_toggles allowing ROLE_MEMBER (legacy_rid), restricting channel 1001,
            # and blocking banned_rid via disabled_roles.
            conn.execute(
                """
                INSERT INTO command_toggles
                    (guild_id, command_name, enabled, enabled_roles, allowed_roles,
                     disabled_roles, enabled_channels, cooldown_seconds, owner_only)
                VALUES (?, 'give', 1, ?, ?, ?, '[1001]', 0, 0)
                """,
                (GUILD_A, json.dumps([legacy_rid]), json.dumps([legacy_rid]), json.dumps([banned_rid])),
            )
            conn.commit()
        finally:
            conn.close()

        # 1. No command_access_policies row -> legacy enabled_roles applies unchanged!
        self.assertEqual(self._run_both_gates("give", reg_member), (True, True))
        self.assertEqual(self._run_both_gates("give", mod_member), (False, False))

        # 2. Insert command_access_policies mode='roles' [ROLE_MOD] -> supersedes legacy ROLE_MEMBER
        #    without deleting command_toggles.enabled_roles!
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                VALUES (?, 'give', ?, 'roles', ?, ?, '2026-12-04T00:00:00Z')
                """,
                (GUILD_A, CMD_GIVE_ID, json.dumps([str(mod_rid)]), ADMIN_USER_ID),
            )
            conn.commit()
            preserved_legacy = conn.execute(
                "SELECT enabled_roles FROM command_toggles WHERE guild_id=? AND command_name='give'",
                (GUILD_A,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(json.loads(preserved_legacy), [legacy_rid])

        self.assertEqual(self._run_both_gates("give", reg_member), (False, False))
        self.assertEqual(self._run_both_gates("give", mod_member), (True, True))
        self.assertEqual(self._run_both_gates("give", discord_admin), (True, True))
        self.assertEqual(self._run_both_gates("give", guild_owner), (True, True))
        self.assertEqual(self._run_both_gates("give", dash_owner_non_admin), (False, False))

        # 3. Verify Discord Admin / Guild Owner pass-through does NOT bypass channel whitelist,
        #    disabled_roles, owner_only, or enabled=0 kill switch!
        self.assertEqual(self._run_both_gates("give", discord_admin, channel_id=9999), (False, False))
        admin_with_banned_role = self._make_member(ADMIN_USER_ID, [banned_rid], is_admin=True)
        self.assertEqual(self._run_both_gates("give", admin_with_banned_role), (False, False))

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE command_toggles SET owner_only=1 WHERE guild_id=? AND command_name='give'", (GUILD_A,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self._run_both_gates("give", discord_admin), (False, False))
        self.assertEqual(self._run_both_gates("give", guild_owner), (True, True))

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE command_toggles SET enabled=0 WHERE guild_id=? AND command_name='give'", (GUILD_A,))
            conn.commit()
        finally:
            conn.close()
        # Kill switch blocks EVERYONE including Guild Owner!
        self.assertEqual(self._run_both_gates("give", guild_owner), (False, False))

        # Re-enable toggle and test mode='administrators' & mode='everyone' & malformed fail-closed
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE command_toggles SET enabled=1, owner_only=0 WHERE guild_id=? AND command_name='give'", (GUILD_A,))
            conn.execute("UPDATE command_access_policies SET access_mode='administrators', role_ids_json='[]' WHERE guild_id=? AND command_name='give'", (GUILD_A,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self._run_both_gates("give", mod_member), (False, False))
        self.assertEqual(self._run_both_gates("give", discord_admin), (True, True))
        self.assertEqual(self._run_both_gates("give", guild_owner), (True, True))

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE command_access_policies SET access_mode='everyone', role_ids_json='[]' WHERE guild_id=? AND command_name='give'", (GUILD_A,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self._run_both_gates("give", reg_member), (True, True))

        # Malformed role_ids_json (e.g., empty roles in 'roles' mode or corrupted JSON) fails closed even for Guild Owner!
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("UPDATE command_access_policies SET access_mode='roles', role_ids_json='[]' WHERE guild_id=? AND command_name='give'", (GUILD_A,))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self._run_both_gates("give", guild_owner), (False, False))

    def test_category_c_runtime_permission_check_still_enforced_when_delegated(self) -> None:
        """Granting /kick visibility to a role without kick_members never grants kick execution."""
        import discord
        from discord import app_commands
        from cogs.command_aliases import _run_slash_checks
        from cogs.moderation import Moderation

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                VALUES (?, 'kick', ?, 'roles', ?, ?, '2026-12-04T00:00:00Z')
                """,
                (GUILD_A, CMD_KICK_ID, json.dumps([ROLE_MEMBER]), ADMIN_USER_ID),
            )
            conn.commit()
        finally:
            conn.close()

        member_no_kick = self._make_member(REGULAR_USER_ID, [int(ROLE_MEMBER)], is_admin=False)
        # Passes the Command Access policy gate on both Slash & Alias...
        self.assertEqual(self._run_both_gates("kick", member_no_kick), (True, True))

        # ...but the real Moderation.kick command's @has_permissions(kick_members=True) check STILL rejects on BOTH paths!
        self.assertTrue(len(Moderation.kick.checks) >= 1)
        fake_itx = SimpleNamespace(
            guild=SimpleNamespace(id=GUILD_A),
            user=member_no_kick,
            permissions=discord.Permissions.none(),
        )
        # 1. Slash command check raises MissingPermissions
        with self.assertRaises(app_commands.MissingPermissions):
            dash_app.run_async(Moderation.kick._check_can_run(fake_itx))
        # 2. Bare-word alias check returns (False, '...Kick Members...')
        alias_chk_ok, alias_chk_msg = dash_app.run_async(
            _run_slash_checks(Moderation.kick.checks, fake_itx)
        )
        self.assertFalse(alias_chk_ok)
        self.assertIn("Kick Members", alias_chk_msg or "")


class Phase21RemediationRegressionTests(_BasePhase2TestCase):
    """Phase 2.1 targeted security & consistency regression suite (F-01 through F-08)."""

    def _new_authed_client(
        self,
        *,
        user_id: int = ADMIN_USER_ID,
        guild_id: int = GUILD_A,
        scopes: str = oauth_vault.COMMAND_PERMISSIONS_OAUTH_SCOPES,
    ):
        cli = dash_app.app.test_client()
        csrf = f"csrf_{user_id}_{guild_id}"
        exp_at = time.time() + 86400
        oauth_sid = oauth_vault.store_oauth_tokens(
            user_id=user_id,
            access_token=USER_BEARER_SECRET,
            refresh_token=REFRESH_TOKEN_SECRET,
            scopes=scopes,
            expires_in=3600,
            session_expires_at=exp_at,
        )
        with cli.session_transaction() as sess:
            sess["user"] = {"id": str(user_id), "username": "tester", "avatar": None}
            sess["expires_at"] = exp_at
            sess["csrf_token"] = csrf
            sess["guild_id"] = int(guild_id)
            sess["oauth_session_id"] = oauth_sid
        return cli, {"X-CSRF-Token": csrf, "X-Guild-ID": str(guild_id)}

    def test_f07_phase2_schema_verified_independently(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            cols = {
                r[1]: r
                for r in conn.execute("PRAGMA table_info(command_access_policies)").fetchall()
            }
            # Verify CHECK constraint rejects invalid access_mode at SQLite level
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO command_access_policies
                        (guild_id, command_name, discord_command_id, access_mode,
                         role_ids_json, updated_by, updated_at)
                    VALUES (?, 'give', ?, 'invalid_mode', '[]', ?, '2026-12-04T00:00:00Z')
                    """,
                    (GUILD_A, CMD_GIVE_ID, ADMIN_USER_ID),
                )
        finally:
            conn.close()

        self.assertIn("command_access_policies", tables)
        self.assertNotIn("discord_registered_commands", tables)
        self.assertEqual(
            set(cols.keys()),
            {
                "guild_id",
                "command_name",
                "discord_command_id",
                "access_mode",
                "role_ids_json",
                "updated_by",
                "updated_at",
            },
        )

    def test_f01_concurrent_saves_serialized_and_never_split_brain(self) -> None:
        """Two concurrent saves on (GUILD_A, 'give') with adversarial DB delay never split-brain."""
        state_lock = threading.Lock()
        live_discord_perms: dict[str, list[dict]] = {}

        def stateful_get(url: str, headers=None, timeout=10):
            if url.endswith(f"/applications/{APP_ID}/commands"):
                return _fake_resp(200, _default_live_commands())
            if url.endswith("/commands/permissions"):
                with state_lock:
                    entries = [
                        {
                            "id": cid,
                            "application_id": APP_ID,
                            "guild_id": str(GUILD_A),
                            "permissions": list(perms),
                        }
                        for cid, perms in live_discord_perms.items()
                    ]
                return _fake_resp(200, entries)
            if url == f"{dcp.DISCORD_API}/guilds/{GUILD_A}":
                return _fake_resp(
                    200,
                    {
                        "id": str(GUILD_A),
                        "owner_id": str(GUILD_OWNER_ID),
                        "roles": _default_guild_roles(GUILD_A),
                    },
                )
            prefix = f"{dcp.DISCORD_API}/guilds/{GUILD_A}/members/"
            if url.startswith(prefix):
                uid = int(url[len(prefix):])
                return _fake_resp(200, {"user": {"id": str(uid)}, "roles": [ROLE_ADMIN]})
            raise AssertionError(f"Unexpected GET {url}")

        def stateful_put(url: str, headers=None, json=None, timeout=10):
            cid = url.split("/commands/")[1].split("/permissions")[0]
            gid_in_url = url.split("/guilds/")[1].split("/commands/")[0]
            with state_lock:
                live_discord_perms[cid] = [dict(p) for p in json["permissions"]]
            return _fake_resp(
                200,
                {
                    "id": cid,
                    "application_id": APP_ID,
                    "guild_id": gid_in_url,
                    "permissions": [dict(p) for p in json["permissions"]],
                },
            )

        real_upsert = dash_app._upsert_command_access_policy_db

        async def delayed_first_upsert(**kwargs):
            # Without _command_access_save_lock, delaying 'administrators' SQLite commit
            # would let 'roles' finish Discord PUT #2 + SQLite #1 first and then overwrite
            # SQLite #2 with 'administrators', creating permanent Discord/SQLite split-brain!
            if kwargs.get("access_mode") == "administrators":
                await asyncio.sleep(0.08)
            return await real_upsert(**kwargs)

        import asyncio

        results: dict[str, tuple[int, dict]] = {}
        start_gate = threading.Barrier(2)

        def worker(name: str, payload: dict):
            cli, hdrs = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
            start_gate.wait(timeout=5.0)
            resp = cli.post("/api/commands/access/give", json=payload, headers=hdrs)
            results[name] = (resp.status_code, resp.get_json())

        with patch.object(dcp._req, "get", side_effect=stateful_get), patch.object(
            dcp._req, "put", side_effect=stateful_put
        ), patch.object(dash_app, "_upsert_command_access_policy_db", side_effect=delayed_first_upsert):
            t1 = threading.Thread(target=worker, args=("save_admin", {"mode": "administrators"}))
            t2 = threading.Thread(target=worker, args=("save_roles", {"mode": "roles", "role_ids": [ROLE_MOD]}))
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)

        self.assertEqual(results["save_admin"][0], 200)
        self.assertEqual(results["save_roles"][0], 200)

        # Verify GET /api/commands/access reports 'in_sync' (NEVER 'discord_drift'!)
        cli_check, _ = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        with patch.object(dcp._req, "get", side_effect=stateful_get):
            get_resp = cli_check.get("/api/commands/access?refresh=1")
        self.assertEqual(get_resp.status_code, 200)
        give_entry = next(
            c for c in get_resp.get_json()["commands"] if c["command_name"] == "give"
        )
        self.assertEqual(
            give_entry["sync_status"],
            "in_sync",
            f"Split-brain detected between Discord ({give_entry['discord_overrides']}) "
            f"and SQLite ({give_entry['stored_policy']})!",
        )

    def test_f01_concurrent_failure_does_not_clobber_peer_and_unrelated_keys_run_parallel(self) -> None:
        """One failing save compensates cleanly without clobbering the succeeding save; distinct keys do not block."""
        state_lock = threading.Lock()
        live_discord_perms: dict[tuple[str, str], list[dict]] = {}
        cmds_with_wallet = _default_live_commands() + [
            {
                "id": "910000000000000099",
                "name": "wallet",
                "description": "View wallet",
                "type": 1,
                "default_member_permissions": None,
                "version": "1",
            }
        ]

        def stateful_get(url: str, headers=None, timeout=10):
            if url.endswith(f"/applications/{APP_ID}/commands"):
                return _fake_resp(200, cmds_with_wallet)
            if url.endswith("/commands/permissions"):
                gid_str = url.split("/guilds/")[1].split("/commands/")[0]
                with state_lock:
                    entries = [
                        {
                            "id": cid,
                            "application_id": APP_ID,
                            "guild_id": gid_str,
                            "permissions": list(perms),
                        }
                        for (g, cid), perms in live_discord_perms.items()
                        if g == gid_str
                    ]
                return _fake_resp(200, entries)
            for gid in (GUILD_A, GUILD_B):
                if url == f"{dcp.DISCORD_API}/guilds/{gid}":
                    return _fake_resp(
                        200,
                        {
                            "id": str(gid),
                            "owner_id": str(GUILD_OWNER_ID),
                            "roles": _default_guild_roles(gid),
                        },
                    )
                prefix = f"{dcp.DISCORD_API}/guilds/{gid}/members/"
                if url.startswith(prefix):
                    uid = int(url[len(prefix):])
                    return _fake_resp(200, {"user": {"id": str(uid)}, "roles": [ROLE_ADMIN]})
            raise AssertionError(f"Unexpected GET {url}")

        # Part A: Prove unrelated commands ('give' vs 'wallet') and guilds (GUILD_A vs GUILD_B)
        # enter PUT simultaneously (would deadlock/timeout if serialized on one global lock!).
        parallel_cmd_barrier = threading.Barrier(2)

        def parallel_put_cmds(url: str, headers=None, json=None, timeout=10):
            parallel_cmd_barrier.wait(timeout=3.0)
            cid = url.split("/commands/")[1].split("/permissions")[0]
            gid_str = url.split("/guilds/")[1].split("/commands/")[0]
            with state_lock:
                live_discord_perms[(gid_str, cid)] = [dict(p) for p in json["permissions"]]
            return _fake_resp(
                200,
                {"id": cid, "application_id": APP_ID, "guild_id": gid_str, "permissions": list(json["permissions"])},
            )

        par_results: dict[str, int] = {}

        def run_post(label: str, gid: int, cmd: str):
            cli, hdrs = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=gid)
            r = cli.post(f"/api/commands/access/{cmd}", json={"mode": "everyone"}, headers=hdrs)
            par_results[label] = r.status_code

        with patch.object(dcp._req, "get", side_effect=stateful_get), patch.object(
            dcp._req, "put", side_effect=parallel_put_cmds
        ):
            ta = threading.Thread(target=run_post, args=("give_a", GUILD_A, "give"))
            tb = threading.Thread(target=run_post, args=("wallet_a", GUILD_A, "wallet"))
            ta.start()
            tb.start()
            ta.join(timeout=8.0)
            tb.join(timeout=8.0)
        self.assertEqual(par_results, {"give_a": 200, "wallet_a": 200})

        parallel_guild_barrier = threading.Barrier(2)

        def parallel_put_guilds(url: str, headers=None, json=None, timeout=10):
            parallel_guild_barrier.wait(timeout=3.0)
            cid = url.split("/commands/")[1].split("/permissions")[0]
            gid_str = url.split("/guilds/")[1].split("/commands/")[0]
            with state_lock:
                live_discord_perms[(gid_str, cid)] = [dict(p) for p in json["permissions"]]
            return _fake_resp(
                200,
                {"id": cid, "application_id": APP_ID, "guild_id": gid_str, "permissions": list(json["permissions"])},
            )

        par_guild_results: dict[str, int] = {}

        def run_guild_post(label: str, gid: int):
            cli, hdrs = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=gid)
            r = cli.post("/api/commands/access/give", json={"mode": "administrators"}, headers=hdrs)
            par_guild_results[label] = r.status_code

        with patch.object(dcp._req, "get", side_effect=stateful_get), patch.object(
            dcp._req, "put", side_effect=parallel_put_guilds
        ):
            tg1 = threading.Thread(target=run_guild_post, args=("ga", GUILD_A))
            tg2 = threading.Thread(target=run_guild_post, args=("gb", GUILD_B))
            tg1.start()
            tg2.start()
            tg1.join(timeout=8.0)
            tg2.join(timeout=8.0)
        self.assertEqual(par_guild_results, {"ga": 200, "gb": 200})

        # Part B: Concurrent save on (GUILD_A, 'give') where 'roles' fails SQLite and 'everyone' succeeds
        real_upsert = dash_app._upsert_command_access_policy_db

        async def fail_roles_only(**kwargs):
            if kwargs.get("access_mode") == "roles":
                raise sqlite3.OperationalError("simulated disk error on roles")
            return await real_upsert(**kwargs)

        def normal_put(url: str, headers=None, json=None, timeout=10):
            cid = url.split("/commands/")[1].split("/permissions")[0]
            gid_str = url.split("/guilds/")[1].split("/commands/")[0]
            with state_lock:
                live_discord_perms[(gid_str, cid)] = [dict(p) for p in json["permissions"]]
            return _fake_resp(
                200,
                {"id": cid, "application_id": APP_ID, "guild_id": gid_str, "permissions": list(json["permissions"])},
            )

        mix_results: dict[str, tuple[int, dict]] = {}
        mix_barrier = threading.Barrier(2)

        def run_mix(label: str, payload: dict):
            cli, hdrs = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
            mix_barrier.wait(timeout=5.0)
            r = cli.post("/api/commands/access/give", json=payload, headers=hdrs)
            mix_results[label] = (r.status_code, r.get_json())

        with patch.object(dcp._req, "get", side_effect=stateful_get), patch.object(
            dcp._req, "put", side_effect=normal_put
        ), patch.object(dash_app, "_upsert_command_access_policy_db", side_effect=fail_roles_only):
            tf = threading.Thread(target=run_mix, args=("fail_roles", {"mode": "roles", "role_ids": [ROLE_MOD]}))
            ts = threading.Thread(target=run_mix, args=("ok_everyone", {"mode": "everyone"}))
            tf.start()
            ts.start()
            tf.join(timeout=8.0)
            ts.join(timeout=8.0)

        self.assertEqual(mix_results["fail_roles"][0], 500)
        self.assertEqual(mix_results["fail_roles"][1]["code"], "persistence_failed_compensated")
        self.assertEqual(mix_results["ok_everyone"][0], 200)

        # Discord and SQLite must both reflect 'everyone' (in_sync)!
        cli_verify, _ = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        with patch.object(dcp._req, "get", side_effect=stateful_get):
            g_ver = cli_verify.get("/api/commands/access?refresh=1")
        give_ver = next(c for c in g_ver.get_json()["commands"] if c["command_name"] == "give")
        self.assertEqual(give_ver["sync_status"], "in_sync")
        self.assertEqual(give_ver["stored_policy"]["access_mode"], "everyone")

    def test_f01_ambiguous_sqlite_commit_superseded_and_indeterminate_outcomes(self) -> None:
        """Ambiguous post-commit exception succeeds without rollback; superseded/indeterminate never clobber Discord."""
        csrf = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}
        real_upsert = dash_app._upsert_command_access_policy_db

        # 1. Ambiguous commit: row IS committed to SQLite, then exception is raised -> 200 OK, NO rollback PUT!
        async def commit_then_raise(**kwargs):
            await real_upsert(**kwargs)
            raise sqlite3.OperationalError("connection closed after commit")

        fg1, fp1, _, puts1 = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fg1), patch.object(
            dcp._req, "put", side_effect=fp1
        ), patch.object(dash_app, "_upsert_command_access_policy_db", side_effect=commit_then_raise):
            r_amb = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD]},
                headers=headers,
            )
        self.assertEqual(r_amb.status_code, 200, r_amb.get_json())
        self.assertEqual(len(puts1), 1, "Must NOT issue a rollback PUT when the intended row actually committed!")

        # 2. Superseded row: upsert raises AND a different newer policy exists in SQLite -> 500 without rollback PUT!
        async def superseded_then_raise(**kwargs):
            await real_upsert(
                guild_id=kwargs["guild_id"],
                command_name=kwargs["command_name"],
                discord_command_id=kwargs["discord_command_id"],
                access_mode="everyone",
                role_ids=[],
                updated_by=GUILD_OWNER_ID,
                updated_at="2099-01-01T00:00:00+00:00",
            )
            raise sqlite3.OperationalError("write conflict")

        fg2, fp2, _, puts2 = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fg2), patch.object(
            dcp._req, "put", side_effect=fp2
        ), patch.object(dash_app, "_upsert_command_access_policy_db", side_effect=superseded_then_raise):
            r_sup = self.client.post(
                "/api/commands/access/give",
                json={"mode": "administrators"},
                headers=headers,
            )
        self.assertEqual(r_sup.status_code, 500)
        sup_body = r_sup.get_json()
        self.assertEqual(sup_body["code"], "persistence_superseded_no_rollback")
        self.assertFalse(sup_body["compensated"])
        self.assertTrue(sup_body["partial_failure"])
        self.assertEqual(len(puts2), 1, "Must NOT overwrite newer policy with stale prior snapshot!")

        # 3. Indeterminate DB state (both upsert and re-read fail after baseline read) -> preserve state, NO rollback PUT!
        read_calls = {"n": 0}
        real_read_single = dash_app._load_single_command_access_policy_db

        async def baseline_ok_then_reread_fails(gid: int, cmd_name: str):
            read_calls["n"] += 1
            if read_calls["n"] == 1:
                return await real_read_single(gid, cmd_name)
            raise sqlite3.OperationalError("database disk I/O error during re-read")

        fg3, fp3, _, puts3 = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fg3), patch.object(
            dcp._req, "put", side_effect=fp3
        ), patch.object(
            dash_app, "_upsert_command_access_policy_db", side_effect=sqlite3.OperationalError("disk error")
        ), patch.object(
            dash_app, "_load_single_command_access_policy_db", side_effect=baseline_ok_then_reread_fails
        ):
            r_ind = self.client.post(
                "/api/commands/access/give",
                json={"mode": "everyone"},
                headers=headers,
            )
        self.assertEqual(r_ind.status_code, 500)
        ind_body = r_ind.get_json()
        self.assertEqual(ind_body["code"], "persistence_outcome_indeterminate")
        self.assertFalse(ind_body["compensated"])
        self.assertTrue(ind_body["partial_failure"])
        self.assertEqual(len(puts3), 1)

    def test_f02_real_discord_models_uncached_user_and_channel_admin_never_elevates(self) -> None:
        """Real discord.Guild / TextChannel / Member / User: uncached User never crashes; channel Admin never grants guild Admin."""
        import discord
        from discord.ext import commands as ext_commands
        from cogs.command_aliases import AliasGateError, CommandAliases, PrefixInteraction
        from main import NeroCommandTree
        from utils import security_gate

        security_gate.boot_guards()
        bot = ext_commands.Bot(command_prefix="!", intents=discord.Intents.none(), tree_cls=NeroCommandTree)
        security_gate.boot_guards(bot)
        state = bot._connection

        guild_payload = {
            "id": str(GUILD_A),
            "name": "Real Model Guild",
            "owner_id": str(GUILD_OWNER_ID),
            "roles": [
                {
                    "id": str(GUILD_A),
                    "name": "@everyone",
                    "permissions": "0",
                    "position": 0,
                    "color": 0,
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                },
                {
                    "id": ROLE_MOD,
                    "name": "Mod",
                    "permissions": str(dcp.PERM_KICK_MEMBERS),
                    "position": 5,
                    "color": 0,
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                },
                {
                    "id": ROLE_ADMIN,
                    "name": "GuildAdmin",
                    "permissions": str(dcp.PERM_ADMINISTRATOR),
                    "position": 20,
                    "color": 0,
                    "hoist": False,
                    "managed": False,
                    "mentionable": False,
                },
            ],
            "channels": [],
        }
        real_guild = discord.Guild(data=guild_payload, state=state)
        state._guilds[GUILD_A] = real_guild

        # Real TextChannel granting channel-overwrite ADMINISTRATOR to REGULAR_USER_ID!
        ch_payload = {
            "id": "1001",
            "type": 0,
            "name": "general",
            "guild_id": str(GUILD_A),
            "position": 0,
            "permission_overwrites": [
                {
                    "id": str(REGULAR_USER_ID),
                    "type": 1,
                    "allow": str(dcp.PERM_ADMINISTRATOR),
                    "deny": "0",
                }
            ],
        }
        real_channel = discord.TextChannel(state=state, guild=real_guild, data=ch_payload)

        cached_non_admin = discord.Member(
            data={
                "user": {"id": str(REGULAR_USER_ID), "username": "reg", "discriminator": "0", "avatar": None},
                "roles": [],
                "joined_at": "2026-01-01T00:00:00+00:00",
                "deaf": False,
                "mute": False,
                "flags": 0,
            },
            guild=real_guild,
            state=state,
        )
        cached_guild_admin = discord.Member(
            data={
                "user": {"id": str(ADMIN_USER_ID), "username": "adm", "discriminator": "0", "avatar": None},
                "roles": [ROLE_ADMIN],
                "joined_at": "2026-01-01T00:00:00+00:00",
                "deaf": False,
                "mute": False,
                "flags": 0,
            },
            guild=real_guild,
            state=state,
        )
        real_guild._add_member(cached_non_admin)
        real_guild._add_member(cached_guild_admin)

        uncached_user = discord.User(
            state=state,
            data={"id": "777777777777777799", "username": "uncached", "discriminator": "0", "avatar": None},
        )
        uncached_owner_user = discord.User(
            state=state,
            data={"id": str(GUILD_OWNER_ID), "username": "owner_u", "discriminator": "0", "avatar": None},
        )

        # Confirm the underlying discord.py pitfall on real objects:
        with self.assertRaises(AttributeError):
            real_channel.permissions_for(uncached_user)  # type: ignore[arg-type]
        # Confirm channel permissions DO report administrator=True while guild_permissions.administrator is False:
        self.assertTrue(real_channel.permissions_for(cached_non_admin).administrator)
        self.assertFalse(cached_non_admin.guild_permissions.administrator)

        def eval_both(cmd_name: str, actor_obj) -> tuple[bool, bool]:
            command_gating._command_cooldowns.clear()
            itx = SimpleNamespace(
                id=int(time.time_ns()) & 0x7FFFFFFFFFFFFFFF,
                type=2,
                guild_id=GUILD_A,
                guild=real_guild,
                channel_id=real_channel.id,
                channel=real_channel,
                user=actor_obj,
                # Even if interaction.permissions claims channel-scoped Administrator, Slash gate must ignore it!
                permissions=discord.Permissions(administrator=True),
                command=SimpleNamespace(qualified_name=cmd_name, name=cmd_name),
                _integration_owners={0: GUILD_A},
                data={"authorizing_integration_owners": {"0": str(GUILD_A)}},
                client=bot,
                _client=bot,
                response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
            )
            ctx = SimpleNamespace(
                bot=bot,
                guild=real_guild,
                author=actor_obj,
                channel=real_channel,
                message=SimpleNamespace(id=1),
            )
            alias_cog = object.__new__(CommandAliases)
            alias_cog.bot = bot
            gate_fn = alias_cog._make_gate(cmd_name)

            async def _go():
                s_ok = await bot.tree.interaction_check(itx)
                try:
                    a_ok = bool(await gate_fn(ctx))
                except AliasGateError:
                    a_ok = False
                return s_ok, a_ok

            return dash_app.run_async(_go())

        try:
            # 1. Public-default '/give' with no policy row: uncached User & cached Member pass WITHOUT crashing!
            self.assertEqual(eval_both("give", uncached_user), (True, True))
            self.assertEqual(eval_both("give", cached_non_admin), (True, True))
            # PrefixInteraction also does not crash on uncached User:
            pi_non_owner = PrefixInteraction(
                SimpleNamespace(author=uncached_user, guild=real_guild, channel=real_channel, message=None)
            )
            self.assertFalse(pi_non_owner.permissions.administrator)
            pi_owner = PrefixInteraction(
                SimpleNamespace(author=uncached_owner_user, guild=real_guild, channel=real_channel, message=None)
            )
            self.assertTrue(pi_owner.permissions.administrator)

            # 2. Policy mode='administrators' on '/give':
            #    - cached_non_admin (has channel Administrator overwrite, NO guild Administrator) -> DENIED on BOTH!
            #    - uncached_user -> DENIED cleanly (no crash) on BOTH!
            #    - uncached_owner_user -> ALLOWED on BOTH!
            #    - cached_guild_admin -> ALLOWED on BOTH!
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    """
                    INSERT INTO command_access_policies
                        (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                    VALUES (?, 'give', ?, 'administrators', '[]', ?, '2026-12-04T00:00:00Z')
                    """,
                    (GUILD_A, CMD_GIVE_ID, ADMIN_USER_ID),
                )
                conn.commit()
            finally:
                conn.close()

            self.assertEqual(eval_both("give", cached_non_admin), (False, False))
            self.assertEqual(eval_both("give", uncached_user), (False, False))
            self.assertEqual(eval_both("give", uncached_owner_user), (True, True))
            self.assertEqual(eval_both("give", cached_guild_admin), (True, True))

            # 3. Policy mode='roles' ([ROLE_MOD]): uncached_user has unavailable role data -> DENIED!
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    "UPDATE command_access_policies SET access_mode='roles', role_ids_json=? WHERE guild_id=? AND command_name='give'",
                    (json.dumps([ROLE_MOD]), GUILD_A),
                )
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(eval_both("give", uncached_user), (False, False))
            self.assertEqual(eval_both("give", uncached_owner_user), (True, True))
        finally:
            dash_app.run_async(bot.close())

    def test_f03_channel_user_override_preflight_timeouts_and_no_member_perms_elevation(self) -> None:
        """Delegated manager blocked on channel (without Manage Channels) & user overrides, active timeouts masked, channel perms ignored."""
        # 1. Channel-scoped member["permissions"] MUST NOT elevate a regular member to Administrator or Manage Guild/Roles!
        role_map = {r["id"]: r for r in _default_guild_roles(GUILD_A)}
        reg_perms = dcp.compute_member_guild_permissions(
            str(GUILD_A),
            str(GUILD_OWNER_ID),
            str(REGULAR_USER_ID),
            {ROLE_MEMBER},
            role_map,
            member_obj={
                "user": {"id": str(REGULAR_USER_ID)},
                "roles": [ROLE_MEMBER],
                "permissions": str(dcp.PERM_ADMINISTRATOR),
            },
        )
        self.assertEqual(reg_perms, 0)
        with self.assertRaises(dcp.CommandAccessValidationError) as ctx_elev:
            dcp.evaluate_discord_user_command_authority(
                guild_snapshot={
                    "guild_id": str(GUILD_A),
                    "owner_id": str(GUILD_OWNER_ID),
                    "roles": _default_guild_roles(GUILD_A),
                    "role_map": role_map,
                    "member": {
                        "user": {"id": str(REGULAR_USER_ID)},
                        "roles": [ROLE_MEMBER],
                        "permissions": str(dcp.PERM_ADMINISTRATOR),
                    },
                },
                acting_user_id=REGULAR_USER_ID,
                selected_role_ids=[],
                existing_command_overrides=[],
                command_obj=_default_live_commands()[0],
                application_overrides=[],
            )
        self.assertEqual(ctx_elev.exception.code, "discord_insufficient_permissions")

        # 2. Timeout masking: active timeout strips MANAGE_GUILD/MANAGE_ROLES from delegated manager;
        #    expired timeout permits; malformed timestamp fails closed; Owner & Admin are exempt!
        now_dt = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
        for bad_until in ("2026-12-04T13:00:00Z", "not-a-timestamp", "2026-12-04T13:00:00", 12345):
            with self.assertRaises(dcp.CommandAccessValidationError) as ctx_to:
                dcp.evaluate_discord_user_command_authority(
                    guild_snapshot={
                        "guild_id": str(GUILD_A),
                        "owner_id": str(GUILD_OWNER_ID),
                        "roles": _default_guild_roles(GUILD_A),
                        "role_map": role_map,
                        "member": {
                            "user": {"id": str(DELEGATED_MGR_ID)},
                            "roles": [ROLE_MGR],
                            "communication_disabled_until": bad_until,
                        },
                    },
                    acting_user_id=DELEGATED_MGR_ID,
                    selected_role_ids=[],
                    existing_command_overrides=[],
                    command_obj=_default_live_commands()[0],
                    application_overrides=[],
                    now=now_dt,
                )
            self.assertEqual(ctx_to.exception.http_status, 403)
            self.assertEqual(ctx_to.exception.code, "discord_insufficient_permissions")
            self.assertTrue(ctx_to.exception.extra.get("timed_out"))

        # Expired timeout on delegated manager succeeds:
        expired_res = dcp.evaluate_discord_user_command_authority(
            guild_snapshot={
                "guild_id": str(GUILD_A),
                "owner_id": str(GUILD_OWNER_ID),
                "roles": _default_guild_roles(GUILD_A),
                "role_map": role_map,
                "member": {
                    "user": {"id": str(DELEGATED_MGR_ID)},
                    "roles": [ROLE_MGR],
                    "communication_disabled_until": "2026-12-04T11:59:59Z",
                },
            },
            acting_user_id=DELEGATED_MGR_ID,
            selected_role_ids=[ROLE_MOD],
            existing_command_overrides=[],
            command_obj=_default_live_commands()[0],
            application_overrides=[],
            now=now_dt,
        )
        self.assertTrue(expired_res["has_manage_perms"])

        # Guild Owner and Discord Admin remain exempt even if future timestamp present:
        for exempt_uid, exempt_roles in ((GUILD_OWNER_ID, []), (ADMIN_USER_ID, [ROLE_ADMIN])):
            ex_res = dcp.evaluate_discord_user_command_authority(
                guild_snapshot={
                    "guild_id": str(GUILD_A),
                    "owner_id": str(GUILD_OWNER_ID),
                    "roles": _default_guild_roles(GUILD_A),
                    "role_map": role_map,
                    "member": {
                        "user": {"id": str(exempt_uid)},
                        "roles": exempt_roles,
                        "communication_disabled_until": "2099-01-01T00:00:00Z",
                    },
                },
                acting_user_id=exempt_uid,
                selected_role_ids=[ROLE_MOD],
                existing_command_overrides=[],
                command_obj=_default_live_commands()[0],
                application_overrides=[],
                now=now_dt,
            )
            self.assertTrue(ex_res["is_discord_admin"])

        # 3. Delegated manager replacing existing CHANNEL override without Manage Channels -> 403 before PUT!
        csrf_mgr = self._login_session(user_id=DELEGATED_MGR_ID, guild_id=GUILD_A)
        hdr_mgr = {"X-CSRF-Token": csrf_mgr, "X-Guild-ID": str(GUILD_A)}
        fg_ch, fp_ch, _, puts_ch = self._mock_discord_router(
            guild_perms_payload=[
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [{"id": "850000000000000001", "type": 3, "permission": False}],
                }
            ]
        )
        with patch.object(dcp._req, "get", side_effect=fg_ch), patch.object(
            dcp._req, "put", side_effect=fp_ch
        ):
            r_ch_block = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD], "confirm_replace": True},
                headers=hdr_mgr,
            )
        self.assertEqual(r_ch_block.status_code, 403)
        self.assertEqual(r_ch_block.get_json()["code"], "missing_manage_channels_permission")
        self.assertEqual(len(puts_ch), 0)

        # Granting Manage Channels to ROLE_MGR allows replacing CHANNEL override when confirm_replace=True:
        roles_with_manage_ch = _default_guild_roles(GUILD_A)
        for r in roles_with_manage_ch:
            if r["id"] == ROLE_MGR:
                r["permissions"] = str(dcp.PERM_MANAGE_GUILD | dcp.PERM_MANAGE_ROLES | dcp.PERM_MANAGE_CHANNELS)
        fg_ch_ok, fp_ch_ok, _, puts_ch_ok = self._mock_discord_router(
            guild_roles=roles_with_manage_ch,
            guild_perms_payload=[
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [{"id": "850000000000000001", "type": 3, "permission": False}],
                }
            ],
        )
        with patch.object(dcp._req, "get", side_effect=fg_ch_ok), patch.object(
            dcp._req, "put", side_effect=fp_ch_ok
        ):
            r_ch_ok = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD], "confirm_replace": True},
                headers=hdr_mgr,
            )
        self.assertEqual(r_ch_ok.status_code, 200)
        self.assertEqual(len(puts_ch_ok), 1)

        # 4. Delegated manager replacing existing USER override -> 403 fail-closed before PUT!
        fg_u, fp_u, _, puts_u = self._mock_discord_router(
            guild_roles=roles_with_manage_ch,
            guild_perms_payload=[
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [{"id": str(REGULAR_USER_ID), "type": 2, "permission": True}],
                }
            ],
        )
        with patch.object(dcp._req, "get", side_effect=fg_u), patch.object(
            dcp._req, "put", side_effect=fp_u
        ):
            r_u_block = self.client.post(
                "/api/commands/access/give",
                json={"mode": "roles", "role_ids": [ROLE_MOD], "confirm_replace": True},
                headers=hdr_mgr,
            )
        self.assertEqual(r_u_block.status_code, 403)
        self.assertEqual(r_u_block.get_json()["code"], "user_override_replace_requires_admin")
        self.assertEqual(len(puts_u), 0)

    def test_f04_effective_permission_precedence_matrix_and_get_post_consistency(self) -> None:
        """Command-level target precedence over app-level restrictions, cross-level channel blocks, and GET/POST parity."""
        gid_str = str(GUILD_A)
        all_ch = str(GUILD_A - 1)
        ch_allowed = "850000000000000001"
        cmd_public = {"name": "give", "default_member_permissions": None}
        cmd_restricted = {"name": "balance", "default_member_permissions": "0"}

        # 1. Restricted default ('0') with no overrides -> effective_access_unconditional is False!
        ev_rest = dcp.evaluate_effective_command_access(
            GUILD_A,
            default_member_permissions="0",
            application_overrides=[],
            command_overrides=[],
        )
        self.assertFalse(ev_rest["effective_access_unconditional"])
        self.assertIn("default_member_permissions_restricted", ev_rest["effective_restriction_reasons"])

        # 2. App @everyone: False overridden by Command @everyone: True -> NOT inherited, unconditional True!
        ev_ov_ev = dcp.evaluate_effective_command_access(
            GUILD_A,
            default_member_permissions="0",
            application_overrides=[{"id": gid_str, "type": 1, "permission": False}],
            command_overrides=[{"id": gid_str, "type": 1, "permission": True}],
        )
        self.assertEqual(ev_ov_ev["inherited_restrictions"], [])
        self.assertFalse(ev_ov_ev["has_inherited_restrictions"])
        self.assertTrue(ev_ov_ev["effective_access_unconditional"])

        # 3. App role deny overridden by Command role grant -> role_denied suppressed & member can use command!
        app_role_deny = [{"id": ROLE_MOD, "type": 1, "permission": False}]
        cmd_role_grant = [
            {"id": gid_str, "type": 1, "permission": False},
            {"id": ROLE_MOD, "type": 1, "permission": True},
        ]
        ev_role = dcp.evaluate_effective_command_access(
            GUILD_A,
            default_member_permissions=None,
            application_overrides=app_role_deny,
            command_overrides=cmd_role_grant,
        )
        self.assertEqual(ev_role["inherited_restrictions"], [])
        self.assertFalse(ev_role["effective_access_unconditional"])
        self.assertTrue(
            dcp.can_discord_member_use_command(
                guild_id_str=gid_str,
                user_id_str=str(REGULAR_USER_ID),
                member_role_ids={ROLE_MOD},
                user_guild_perms=0,
                is_guild_owner=False,
                command_obj=cmd_public,
                application_overrides=app_role_deny,
                command_overrides=cmd_role_grant,
            )
        )

        # 4. App user deny vs Command @everyone: True (user STILL denied) vs Command user grant (user ALLOWED)!
        app_user_deny = [{"id": str(REGULAR_USER_ID), "type": 2, "permission": False}]
        self.assertFalse(
            dcp.can_discord_member_use_command(
                guild_id_str=gid_str,
                user_id_str=str(REGULAR_USER_ID),
                member_role_ids={ROLE_MEMBER},
                user_guild_perms=0,
                is_guild_owner=False,
                command_obj=cmd_public,
                application_overrides=app_user_deny,
                command_overrides=[{"id": gid_str, "type": 1, "permission": True}],
            )
        )
        ev_user_ov = dcp.evaluate_effective_command_access(
            GUILD_A,
            default_member_permissions=None,
            application_overrides=app_user_deny,
            command_overrides=[{"id": str(REGULAR_USER_ID), "type": 2, "permission": True}],
        )
        self.assertEqual(ev_user_ov["inherited_restrictions"], [])
        self.assertTrue(ev_user_ov["effective_access_unconditional"])
        self.assertTrue(
            dcp.can_discord_member_use_command(
                guild_id_str=gid_str,
                user_id_str=str(REGULAR_USER_ID),
                member_role_ids={ROLE_MEMBER},
                user_guild_perms=0,
                is_guild_owner=False,
                command_obj=cmd_public,
                application_overrides=app_user_deny,
                command_overrides=[{"id": str(REGULAR_USER_ID), "type": 2, "permission": True}],
            )
        )

        # 5. All Channels = False + App #ch1 = True + Command #ch1 = False -> ALL channels blocked!
        app_ch_allowlist = [
            {"id": all_ch, "type": 3, "permission": False},
            {"id": ch_allowed, "type": 3, "permission": True},
        ]
        cmd_ch_deny = [{"id": ch_allowed, "type": 3, "permission": False}]
        self.assertFalse(
            dcp.can_discord_member_use_command(
                guild_id_str=gid_str,
                user_id_str=str(REGULAR_USER_ID),
                member_role_ids={ROLE_MEMBER},
                user_guild_perms=0,
                is_guild_owner=False,
                command_obj=cmd_public,
                application_overrides=app_ch_allowlist,
                command_overrides=cmd_ch_deny,
            )
        )
        ev_ch_dead = dcp.evaluate_effective_command_access(
            GUILD_A,
            default_member_permissions=None,
            application_overrides=app_ch_allowlist,
            command_overrides=cmd_ch_deny,
        )
        self.assertFalse(ev_ch_dead["effective_access_unconditional"])
        self.assertIn("all_channels_blocked", ev_ch_dead["effective_restriction_reasons"])

        # 6. End-to-end GET & POST consistency when App has @everyone: False and /give is saved as mode='everyone'!
        csrf = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}
        live_perms_list = [
            {
                "id": APP_ID,
                "application_id": APP_ID,
                "guild_id": gid_str,
                "permissions": [{"id": gid_str, "type": 1, "permission": False}],
            }
        ]

        def put_updating_list(url, h, j):
            live_perms_list[:] = [e for e in live_perms_list if e["id"] != CMD_GIVE_ID] + [
                {
                    "id": CMD_GIVE_ID,
                    "application_id": APP_ID,
                    "guild_id": gid_str,
                    "permissions": list(j["permissions"]),
                }
            ]
            return _fake_resp(
                200,
                {"id": CMD_GIVE_ID, "application_id": APP_ID, "guild_id": gid_str, "permissions": list(j["permissions"])},
            )

        fg, fp, _, _ = self._mock_discord_router(
            guild_perms_payload=live_perms_list,
            put_handler=put_updating_list,
        )
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(
            dcp._req, "put", side_effect=fp
        ):
            r_post = self.client.post("/api/commands/access/give", json={"mode": "everyone"}, headers=headers)
            r_get = self.client.get("/api/commands/access?refresh=1")

        self.assertEqual(r_post.status_code, 200)
        self.assertEqual(r_get.status_code, 200)
        post_json = r_post.get_json()
        get_json = r_get.get_json()
        give_cmd = next(c for c in get_json["commands"] if c["command_name"] == "give")
        bal_cmd = next(c for c in get_json["commands"] if c["command_name"] == "balance")

        # On /give (overridden to @everyone=True), inherited @everyone=False is gone & unconditional is True on BOTH POST and GET!
        self.assertEqual(post_json["inherited_restrictions"], [])
        self.assertFalse(post_json["has_inherited_restrictions"])
        self.assertTrue(post_json["effective_access_unconditional"])
        self.assertEqual(give_cmd["inherited_restrictions"], post_json["inherited_restrictions"])
        self.assertEqual(give_cmd["has_inherited_restrictions"], post_json["has_inherited_restrictions"])
        self.assertEqual(give_cmd["effective_access_unconditional"], post_json["effective_access_unconditional"])

        # Meanwhile unoverridden /balance still reports inherited @everyone=False and unconditional=False!
        self.assertTrue(bal_cmd["has_inherited_restrictions"])
        self.assertFalse(bal_cmd["effective_access_unconditional"])

    def test_f05_default_slash_alias_parity_legacy_overlap_and_gateway_drift(self) -> None:
        """Restricted-default aliases stay Admin-only until policy exists; legacy APIs reject silent role overlap; Gateway event invalidates cache."""
        import discord
        from discord.ext import commands as ext_commands
        from cogs.command_aliases import AliasGateError, CommandAliases
        import main as nero_main
        from utils import security_gate

        security_gate.boot_guards()
        bot = ext_commands.Bot(
            command_prefix="!",
            intents=discord.Intents.none(),
            tree_cls=nero_main.NeroCommandTree,
        )
        security_gate.boot_guards(bot)

        # Register real public ('give'), real restricted ('balance'), and ContextMenu ('Report Message') commands on NeroCommandTree
        async def _give_cb(interaction):
            pass

        _give_cb.__annotations__ = {"interaction": discord.Interaction}
        give_app_cmd = discord.app_commands.Command(name="give", description="Give coins", callback=_give_cb)

        async def _bal_cb(interaction):
            pass

        _bal_cb.__annotations__ = {"interaction": discord.Interaction}
        bal_app_cmd = discord.app_commands.Command(name="balance", description="Balance", callback=_bal_cb)

        async def _report_cb(interaction, message):
            pass

        _report_cb.__annotations__ = {"interaction": discord.Interaction, "message": discord.Message}
        ctx_menu = discord.app_commands.ContextMenu(name="Report Message", callback=_report_cb)
        bot.tree.add_command(give_app_cmd)
        bot.tree.add_command(bal_app_cmd)
        bot.tree.add_command(ctx_menu)

        fake_guild = SimpleNamespace(
            id=GUILD_A,
            owner_id=GUILD_OWNER_ID,
            unavailable=False,
            roles=[SimpleNamespace(id=GUILD_A, permissions=discord.Permissions.none())],
            get_member=lambda uid: None,
        )
        bot._connection._guilds[GUILD_A] = fake_guild

        reg_member = SimpleNamespace(
            id=REGULAR_USER_ID,
            guild=fake_guild,
            roles=[SimpleNamespace(id=int(ROLE_MEMBER), permissions=discord.Permissions.none())],
            guild_permissions=discord.Permissions.none(),
        )
        admin_member = SimpleNamespace(
            id=ADMIN_USER_ID,
            guild=fake_guild,
            roles=[SimpleNamespace(id=int(ROLE_ADMIN), permissions=discord.Permissions(administrator=True))],
            guild_permissions=discord.Permissions(administrator=True),
        )
        owner_member = SimpleNamespace(
            id=GUILD_OWNER_ID,
            guild=fake_guild,
            roles=[],
            guild_permissions=discord.Permissions.none(),
        )

        def check_both(cmd_name: str, actor, *, cmd_obj=None) -> tuple[bool, bool]:
            command_gating._command_cooldowns.clear()
            target_cmd = cmd_obj if cmd_obj is not None else bot.tree.get_command(cmd_name)
            if target_cmd is None:
                target_cmd = SimpleNamespace(qualified_name=cmd_name, name=cmd_name)
            itx = SimpleNamespace(
                id=int(time.time_ns()) & 0x7FFFFFFFFFFFFFFF,
                type=2,
                guild_id=GUILD_A,
                guild=fake_guild,
                channel_id=1001,
                user=actor,
                permissions=discord.Permissions.none(),
                command=target_cmd,
                _integration_owners={0: GUILD_A},
                data={"authorizing_integration_owners": {"0": str(GUILD_A)}},
                client=bot,
                _client=bot,
                response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
            )
            ctx = SimpleNamespace(
                bot=bot,
                guild=fake_guild,
                author=actor,
                channel=SimpleNamespace(id=1001),
            )
            alias_cog = object.__new__(CommandAliases)
            alias_cog.bot = bot
            gate_fn = alias_cog._make_gate(cmd_name)

            async def _go():
                s_ok = await bot.tree.interaction_check(itx)
                try:
                    a_ok = bool(await gate_fn(ctx))
                except AliasGateError:
                    a_ok = False
                return s_ok, a_ok

            return dash_app.run_async(_go())

        try:
            # 5A.1: Restricted-default '/balance' with no policy and no legacy roles -> Admin/Owner only on BOTH!
            self.assertEqual(check_both("balance", reg_member), (False, False))
            self.assertEqual(check_both("balance", admin_member), (True, True))
            self.assertEqual(check_both("balance", owner_member), (True, True))

            # 5A.2: Public-default '/give' with no policy -> regular member allowed on BOTH!
            self.assertEqual(check_both("give", reg_member), (True, True))

            # 5A.3: Unknown command fails closed even for Guild Owner and Discord Admin!
            self.assertEqual(check_both("nonexistent_cmd_xyz", owner_member), (False, False))
            self.assertEqual(check_both("nonexistent_cmd_xyz", admin_member), (False, False))

            # 5A.4: ContextMenu 'Report Message' works on Slash, fails closed on bare-word Alias!
            self.assertEqual(check_both("Report Message", reg_member, cmd_obj=ctx_menu), (True, False))

            # 5A.5: Legacy enabled_roles on restricted-default '/balance' CANNOT widen access to non-Admin!
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    """
                    INSERT INTO command_toggles (guild_id, command_name, enabled, enabled_roles, allowed_roles)
                    VALUES (?, 'balance', 1, ?, ?)
                    """,
                    (GUILD_A, json.dumps([int(ROLE_MEMBER)]), json.dumps([int(ROLE_MEMBER)])),
                )
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(check_both("balance", reg_member), (False, False))

            # 5A.6: Explicit new command_access_policies row on '/balance' DOES delegate to ROLE_MEMBER!
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    """
                    INSERT INTO command_access_policies
                        (guild_id, command_name, discord_command_id, access_mode, role_ids_json, updated_by, updated_at)
                    VALUES (?, 'balance', ?, 'roles', ?, ?, '2026-12-04T00:00:00Z')
                    """,
                    (GUILD_A, CMD_BALANCE_ID, json.dumps([ROLE_MEMBER]), ADMIN_USER_ID),
                )
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(check_both("balance", reg_member), (True, True))
        finally:
            dash_app.run_async(bot.close())

        # 5C: Legacy /api/commands/settings/<cmd>, /api/commands/bulk-restrict, and GET legacy_access_superseded
        csrf = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        hdrs = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}

        # GET /api/commands/settings/balance reports access_policy_managed & legacy_access_superseded
        r_set_get = self.client.get("/api/commands/settings/balance")
        self.assertEqual(r_set_get.status_code, 200)
        self.assertTrue(r_set_get.get_json()["access_policy_managed"])
        self.assertTrue(r_set_get.get_json()["legacy_access_superseded"])

        # POST /api/commands/settings/balance attempting to set or clear enabled_roles -> 409, legacy data preserved!
        r_set_conflict = self.client.post(
            "/api/commands/settings/balance",
            json={"enabled": True, "enabled_roles": [ROLE_MOD]},
            headers=hdrs,
        )
        self.assertEqual(r_set_conflict.status_code, 409)
        self.assertEqual(r_set_conflict.get_json()["code"], "legacy_role_allowlist_superseded")

        # POST /api/commands/settings/balance updating independent controls (cooldown/channels) -> 200, legacy roles preserved!
        r_set_indep = self.client.post(
            "/api/commands/settings/balance",
            json={"enabled": True, "cooldown_seconds": 12, "disabled_channels": ["1002"]},
            headers=hdrs,
        )
        self.assertEqual(r_set_indep.status_code, 200)
        conn = sqlite3.connect(self.db_path)
        try:
            saved_leg = conn.execute(
                "SELECT cooldown_seconds, enabled_roles, disabled_channels FROM command_toggles WHERE guild_id=? AND command_name='balance'",
                (GUILD_A,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(saved_leg[0], 12)
        self.assertEqual(json.loads(saved_leg[1]), [int(ROLE_MEMBER)])
        self.assertEqual(json.loads(saved_leg[2]), ["1002"])

        # POST /api/commands/bulk-restrict on 'Economy' (contains managed 'balance' + unmanaged commands)
        r_bulk = self.client.post(
            "/api/commands/bulk-restrict",
            json={"category": "Economy", "enabled_roles": [ROLE_MOD]},
            headers=hdrs,
        )
        self.assertEqual(r_bulk.status_code, 200)
        b_json = r_bulk.get_json()
        self.assertEqual(b_json["status"], "partial_skipped_managed")
        self.assertEqual(b_json["code"], "partial_legacy_role_allowlist_skipped")
        self.assertIn("balance", b_json["skipped_commands"])
        self.assertNotIn("balance", b_json["updated_commands"])

        # Verify 'balance' legacy enabled_roles was NOT overwritten by bulk-restrict!
        conn = sqlite3.connect(self.db_path)
        try:
            bal_after_bulk = conn.execute(
                "SELECT enabled_roles FROM command_toggles WHERE guild_id=? AND command_name='balance'",
                (GUILD_A,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(json.loads(bal_after_bulk[0]), [int(ROLE_MEMBER)])

        # 5B: External Discord Integrations update -> Gateway on_raw_app_command_permissions_update -> immediate GET drift detection!
        live_perms = [
            {
                "id": CMD_BALANCE_ID,
                "application_id": APP_ID,
                "guild_id": str(GUILD_A),
                "permissions": [
                    {"id": str(GUILD_A), "type": 1, "permission": False},
                    {"id": ROLE_MEMBER, "type": 1, "permission": True},
                ],
            }
        ]
        fg, fp, _, _ = self._mock_discord_router(guild_perms_payload=live_perms)
        with patch.object(dcp._req, "get", side_effect=fg), patch.object(
            dcp._req, "put", side_effect=fp
        ):
            # 1. Warm the 20s cache: /balance is 'in_sync' and legacy_access_superseded is True!
            r1 = self.client.get("/api/commands/access")
            self.assertEqual(r1.status_code, 200)
            bal1 = next(c for c in r1.get_json()["commands"] if c["command_name"] == "balance")
            self.assertEqual(bal1["sync_status"], "in_sync")
            self.assertTrue(bal1["legacy_access_superseded"])

            # 2. External Discord Integrations edit changes /balance to @everyone: True
            live_perms[:] = [
                {
                    "id": CMD_BALANCE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [{"id": str(GUILD_A), "type": 1, "permission": True}],
                }
            ]
            # Construct a real discord.RawAppCommandPermissionsUpdateEvent and invoke main.on_raw_app_command_permissions_update!
            raw_evt = discord.RawAppCommandPermissionsUpdateEvent(
                data={
                    "id": CMD_BALANCE_ID,
                    "application_id": APP_ID,
                    "guild_id": str(GUILD_A),
                    "permissions": [{"id": str(GUILD_A), "type": 1, "permission": True}],
                },
                state=nero_main.bot._connection,
            )
            dash_app.run_async(nero_main.on_raw_app_command_permissions_update(raw_evt))

            # 3. Immediate GET (WITHOUT ?refresh=1!) evicts cache, detects 'discord_drift', and keeps SQLite policy unchanged!
            r2 = self.client.get("/api/commands/access")
            self.assertEqual(r2.status_code, 200)
            bal2 = next(c for c in r2.get_json()["commands"] if c["command_name"] == "balance")
            self.assertEqual(bal2["sync_status"], "discord_drift")
            self.assertEqual(bal2["stored_policy"]["access_mode"], "roles")

    def test_f06_put_response_identity_strictly_required(self) -> None:
        """Missing, null, malformed, or mismatched id / application_id / guild_id / permissions never persist."""
        csrf = self._login_session(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        headers = {"X-CSRF-Token": csrf, "X-Guild-ID": str(GUILD_A)}
        valid_perms = [{"id": str(GUILD_A), "type": 1, "permission": True}]

        bad_bodies = [
            # Missing id
            {"application_id": APP_ID, "guild_id": str(GUILD_A), "permissions": valid_perms},
            # Null id
            {"id": None, "application_id": APP_ID, "guild_id": str(GUILD_A), "permissions": valid_perms},
            # Missing guild_id
            {"id": CMD_GIVE_ID, "application_id": APP_ID, "permissions": valid_perms},
            # Null guild_id
            {"id": CMD_GIVE_ID, "application_id": APP_ID, "guild_id": None, "permissions": valid_perms},
            # Missing application_id
            {"id": CMD_GIVE_ID, "guild_id": str(GUILD_A), "permissions": valid_perms},
            # Null application_id
            {"id": CMD_GIVE_ID, "application_id": None, "guild_id": str(GUILD_A), "permissions": valid_perms},
            # Mismatched command ID
            {"id": CMD_KICK_ID, "application_id": APP_ID, "guild_id": str(GUILD_A), "permissions": valid_perms},
            # Mismatched guild ID
            {"id": CMD_GIVE_ID, "application_id": APP_ID, "guild_id": str(GUILD_B), "permissions": valid_perms},
            # Mismatched application ID
            {"id": CMD_GIVE_ID, "application_id": "199999999999999999", "guild_id": str(GUILD_A), "permissions": valid_perms},
            # Non-dict JSON body
            ["not", "a", "dict"],
            # Permission tuple mismatch
            {"id": CMD_GIVE_ID, "application_id": APP_ID, "guild_id": str(GUILD_A), "permissions": []},
        ]

        for idx, bad_body in enumerate(bad_bodies):
            with self.subTest(case=idx, body=bad_body):
                fg, fp, _, _ = self._mock_discord_router(
                    put_handler=lambda url, h, j, b=bad_body: _fake_resp(200, b)
                )
                with patch.object(dcp._req, "get", side_effect=fg), patch.object(
                    dcp._req, "put", side_effect=fp
                ):
                    resp = self.client.post(
                        "/api/commands/access/give",
                        json={"mode": "everyone"},
                        headers=headers,
                    )
                self.assertEqual(resp.status_code, 502)
                self.assertEqual(resp.get_json()["code"], "discord_verification_mismatch")

        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM command_access_policies").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_f08_global_registry_refresh_rate_limit_coalescing_and_legitimate_bypass(self) -> None:
        """Repeated GET ?refresh=1 across guilds throttles global /commands eviction while preserving guild refresh, coalescing, and unknown-cmd refresh."""
        fg, fp, recorded_gets, _ = self._mock_discord_router()

        cli_a, _ = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        cli_b, hdr_b = self._new_authed_client(user_id=GUILD_OWNER_ID, guild_id=GUILD_B)

        with patch.object(dcp._req, "get", side_effect=fg), patch.object(
            dcp._req, "put", side_effect=fp
        ):
            # 1. Concurrent cold reads coalesce into ONE /applications/{APP_ID}/commands GET!
            barrier = threading.Barrier(4)
            statuses: list[int] = []

            def cold_reader():
                c, _ = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
                barrier.wait(timeout=5.0)
                r = c.get("/api/commands/access")
                statuses.append(r.status_code)

            threads = [threading.Thread(target=cold_reader) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=8.0)
            self.assertEqual(statuses, [200, 200, 200, 200])
            cmd_gets_initial = [u for u, _ in recorded_gets if u.endswith(f"/applications/{APP_ID}/commands")]
            self.assertEqual(len(cmd_gets_initial), 1)

            # 2. First explicit GET ?refresh=1 is allowed and refreshes global registry (count -> 2)
            r_ref1 = cli_a.get("/api/commands/access?refresh=1")
            self.assertEqual(r_ref1.status_code, 200)
            self.assertFalse(r_ref1.get_json()["global_registry_refresh_throttled"])
            cmd_gets_after_ref1 = [u for u, _ in recorded_gets if u.endswith(f"/applications/{APP_ID}/commands")]
            self.assertEqual(len(cmd_gets_after_ref1), 2)

            # 3. Immediate second GET ?refresh=1 from ANOTHER guild (GUILD_B) is throttled for global /commands
            #    (count stays 2!), while still refreshing GUILD_B's own guild permissions!
            r_ref2 = cli_b.get("/api/commands/access?refresh=1")
            self.assertEqual(r_ref2.status_code, 200)
            self.assertTrue(r_ref2.get_json()["global_registry_refresh_throttled"])
            cmd_gets_after_ref2 = [u for u, _ in recorded_gets if u.endswith(f"/applications/{APP_ID}/commands")]
            self.assertEqual(len(cmd_gets_after_ref2), 2)

            # 4. Legitimate unknown-command POST lookup STILL refreshes global registry immediately (count -> 3)!
            r_unknown = cli_b.post(
                "/api/commands/access/prestige",
                json={"mode": "everyone"},
                headers=hdr_b,
            )
            self.assertEqual(r_unknown.status_code, 404)
            cmd_gets_after_post = [u for u, _ in recorded_gets if u.endswith(f"/applications/{APP_ID}/commands")]
            self.assertEqual(len(cmd_gets_after_post), 3)

        # 5. Once cooldown window elapses, allow_global_registry_forced_refresh returns True again:
        self.assertTrue(
            dcp.allow_global_registry_forced_refresh(
                now_monotonic=time.monotonic() + dcp.GLOBAL_REGISTRY_REFRESH_COOLDOWN_SECONDS + 1.0
            )
        )

    # ── Dashboard integration: Restricted stat/filter + rendered error contract ──

    def _seed_access_policy(
        self, guild_id, command_name, mode, command_id=CMD_GIVE_ID, role_ids=None
    ):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode,
                     role_ids_json, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, '2026-12-05T00:00:00+00:00')
                """,
                (
                    guild_id,
                    command_name,
                    command_id,
                    mode,
                    json.dumps(list(role_ids or [])),
                    ADMIN_USER_ID,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_legacy_restriction(self, guild_id, command_name, field, value):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                f"INSERT INTO command_toggles "
                f"(guild_id, command_name, enabled, {field}, updated_at) "
                f"VALUES (?, ?, 1, ?, CURRENT_TIMESTAMP)",
                (guild_id, command_name, json.dumps(value)),
            )
            conn.commit()
        finally:
            conn.close()

    def _access_payload(self, guild_id=GUILD_A):
        fake_get, fake_put, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            cli, headers = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=guild_id
            )
            body = cli.get("/api/commands/access", headers=headers).get_json()
        return {c["command_name"]: c for c in body["commands"]}

    def _commands_page(self, guild_id=GUILD_A):
        cli, headers = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=guild_id)
        resp = cli.get("/commands", headers=headers)
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    @staticmethod
    def _restricted_count(page):
        match = re.search(r'id="stat-restricted-count"[^>]*>(\d+)<', page)
        return int(match.group(1)) if match else None

    @staticmethod
    def _row_restricted(page, command):
        match = re.search(r'id="cmd-' + re.escape(command) + r'"[^>]*data-restricted="(\d)"', page)
        return match.group(1) if match else None

    def _locked_ab_count(self):
        """Category A/B commands are restricted by authoritative metadata."""
        all_cmds = [
            cmd for cmds in dash_app.COMMAND_CATEGORIES.values() for cmd in cmds
        ]
        return sum(
            1
            for cmd in all_cmds
            if dcp.classify_slash_command(cmd)["category"] in ("A", "B")
        )

    def test_commands_dashboard_restricted_includes_policies_legacy_and_locked(self):
        """Restricted = locked categories + saved policies + legacy rules."""
        locked = self._locked_ab_count()
        self._seed_access_policy(GUILD_A, "give", "administrators")
        # An `everyone` policy is not a restriction.
        self._seed_access_policy(GUILD_A, "kick", "everyone", command_id=CMD_KICK_ID)
        # Legacy role allowlist still counts.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO command_toggles
                    (guild_id, command_name, enabled, enabled_roles, updated_at)
                VALUES (?, 'wallet', 1, ?, CURRENT_TIMESTAMP)
                """,
                (GUILD_A, json.dumps([ROLE_MOD])),
            )
            conn.commit()
        finally:
            conn.close()

        page = self._commands_page()
        self.assertEqual(self._restricted_count(page), locked + 2)  # + give + wallet
        self.assertEqual(self._row_restricted(page, "give"), "1")
        self.assertEqual(self._row_restricted(page, "wallet"), "1")
        self.assertEqual(self._row_restricted(page, "kick"), "0")
        # The row chip states the reason, not a bare "restricted".
        self.assertIn("Restricted — Administrators only", page)
        self.assertIn("Restricted — Legacy role/channel rules", page)

    def test_commands_dashboard_restricted_count_matches_rendered_rows(self):
        """The statistic counts the same registered slash rows the filter shows."""
        page = self._commands_page()
        rows = re.findall(
            r'id="cmd-[^"]+"[^>]*data-discord-command="(\d)"[^>]*data-restricted="(\d)"',
            page,
        )
        self.assertTrue(rows, "no command rows rendered")
        self.assertEqual(
            self._restricted_count(page),
            sum(1 for discord, flag in rows if discord == "1" and flag == "1"),
        )
        # Every restricted row states a reason; unrestricted rows state none.
        restricted = re.findall(
            r'id="cmd-([^"]+)"[^>]*data-restricted="1"[^>]*data-restriction-reasons="([^"]*)"', page
        )
        self.assertTrue(restricted)
        for _cmd, reasons in restricted:
            self.assertTrue(reasons.strip(), "restricted row without a reason")

    def test_commands_dashboard_restricted_stat_excludes_non_discord_rows(self):
        """A prefix-only entry's legacy rule restricts its row, not the stat."""
        self._seed_legacy_restriction(GUILD_A, "afk", "disabled_roles", [ROLE_MOD])
        page = self._commands_page()
        self.assertEqual(self._row_restricted(page, "afk"), "1")
        registered = re.findall(
            r'id="cmd-[^"]+"[^>]*data-discord-command="(\d)"[^>]*data-restricted="(\d)"',
            page,
        )
        expected = sum(
            1 for discord, flag in registered if discord == "1" and flag == "1"
        )
        self.assertGreater(expected, 0)
        self.assertEqual(self._restricted_count(page), expected)

    def test_commands_dashboard_restricted_reasons_come_from_backend_labels(self):
        page = self._commands_page()
        labels = json.loads(
            re.search(
                r"window\.__RESTRICTION_REASON_LABELS__\s*=\s*(\{.*?\});", page, re.S
            ).group(1)
        )
        self.assertEqual(labels, dcp.RESTRICTION_REASON_LABELS)
        # Category A renders the permanent lock reason, B the administrator reason.
        self.assertIn("Permanently locked", labels.values())
        self.assertIn("Administrators only", labels.values())

    def test_effective_restriction_matrix(self):
        """The shared helper is the single source of truth for Restricted."""
        helper = dcp.compute_effective_restriction
        labels = dcp.restriction_reason_labels

        # 1. Administrator-only custom policy.
        r = helper(stored_mode="administrators")
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Administrators only"])

        # 2. Selected-role custom policy.
        r = helper(stored_mode="roles")
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Selected roles"])

        # 3. Everyone custom policy (no other restriction).
        r = helper(stored_mode="everyone")
        self.assertFalse(r["restricted"])
        self.assertEqual(r["reasons"], [])

        # 4. No custom policy + administrator-only Discord default.
        r = helper(default_member_permissions="0")
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Discord default"])

        # 5. No custom policy + another restrictive Discord default.
        for bitmask in ("8", "2", "512"):
            r = helper(default_member_permissions=bitmask)
            self.assertTrue(r["restricted"], bitmask)
            self.assertEqual(labels(r["reasons"]), ["Discord default"], bitmask)

        # 6. Legacy role/channel restriction without a new policy.
        r = helper(legacy_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Legacy role/channel rules"])

        # 7. New policy + legacy restriction: both reported, counted once.
        r = helper(stored_mode="administrators", legacy_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(
            labels(r["reasons"]),
            ["Administrators only", "Legacy role/channel rules"],
        )

        # 8a. Clearing the custom policy leaves the legacy restriction.
        r = helper(stored_mode=None, legacy_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Legacy role/channel rules"])

        # 8b. Clearing the legacy rule leaves the custom policy.
        r = helper(stored_mode="roles", legacy_restricted=False)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Selected roles"])

        # 8c. An explicit Everyone policy overrides the Discord default...
        r = helper(stored_mode="everyone", default_member_permissions="0")
        self.assertFalse(r["restricted"])
        # ...but never hides an independent legacy restriction.
        r = helper(stored_mode="everyone", legacy_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Legacy role/channel rules"])

        # 8d. A legacy enabled-role allowlist is superseded by a saved policy...
        r = helper(stored_mode="everyone", legacy_role_allowlist_restricted=True)
        self.assertFalse(r["restricted"])
        self.assertEqual(r["reasons"], [])
        r = helper(stored_mode="roles", legacy_role_allowlist_restricted=True)
        self.assertEqual(labels(r["reasons"]), ["Selected roles"])
        # ...but remains a real restriction when no policy is authoritative.
        r = helper(legacy_role_allowlist_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Legacy role/channel rules"])
        # Active deny/channel rules are never superseded.
        r = helper(
            stored_mode="everyone",
            legacy_restricted=True,
            legacy_role_allowlist_restricted=True,
        )
        self.assertEqual(labels(r["reasons"]), ["Legacy role/channel rules"])

        # 9. No double-counting: one command yields one boolean.
        r = helper(
            stored_mode="administrators", legacy_restricted=True,
            default_member_permissions="0",
        )
        self.assertIsInstance(r["restricted"], bool)
        self.assertEqual(r["restricted"], True)

        # 11. Category A/B locked states.
        r = helper(policy_kind="excluded")
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Permanently locked"])
        r = helper(policy_kind="admin_locked", locked_mode="administrators")
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Administrators only"])

        # 12. Unregistered non-Discord command: never invent a Discord policy.
        r = helper(
            policy_kind="retired", registered_slash_command=False,
            default_member_permissions="0",
        )
        self.assertFalse(r["restricted"])
        self.assertEqual(r["reasons"], [])
        # A real legacy rule still applies to it.
        r = helper(policy_kind="retired", registered_slash_command=False, legacy_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Legacy role/channel rules"])

    def test_access_api_effective_restriction_uses_live_discord_default(self):
        """The authoritative payload carries the same effective state as rows."""
        fake_get, fake_put, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            cli, headers = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=GUILD_A
            )
            body = cli.get("/api/commands/access", headers=headers).get_json()
        by_name = {c["command_name"]: c for c in body["commands"]}

        # No custom policy + Discord default '0' -> Restricted via Discord default.
        self.assertEqual(by_name["kick"]["stored_policy"], None)
        self.assertEqual(
            by_name["kick"]["effective_restriction"],
            {"restricted": True, "reasons": ["discord_default"]},
        )
        # give has default None and no policy -> unrestricted.
        self.assertFalse(by_name["give"]["effective_restriction"]["restricted"])
        # Category B locked command.
        self.assertEqual(
            by_name["addcoins"]["effective_restriction"]["reasons"],
            ["locked_administrators"],
        )
        # Category A locked command.
        self.assertEqual(
            by_name["backup_now"]["effective_restriction"]["reasons"],
            ["locked_permanent"],
        )

    def test_superseded_legacy_allowlist_does_not_restrict_under_policy(self):
        """A saved policy supersedes the legacy enabled-role allowlist."""
        self._seed_access_policy(GUILD_A, "give", "everyone")
        self._seed_legacy_restriction(GUILD_A, "give", "enabled_roles", [ROLE_MOD])
        give = self._access_payload()["give"]
        self.assertEqual(give["stored_policy"]["access_mode"], "everyone")
        self.assertTrue(give["has_legacy_role_allowlist"])
        self.assertTrue(give["legacy_access_superseded"])
        self.assertFalse(give["legacy_active_restricted"])
        self.assertFalse(give["effective_restriction"]["restricted"])
        self.assertEqual(give["effective_restriction"]["reasons"], [])
        # The server-rendered row agrees with the API payload.
        self.assertEqual(self._row_restricted(self._commands_page(), "give"), "0")

    def test_active_legacy_denied_roles_remain_restricted_under_policy(self):
        """Legacy deny rules still gate execution when a policy exists."""
        self._seed_access_policy(GUILD_A, "give", "everyone")
        self._seed_legacy_restriction(GUILD_A, "give", "disabled_roles", [ROLE_MOD])
        give = self._access_payload()["give"]
        self.assertTrue(give["legacy_active_restricted"])
        self.assertTrue(give["effective_restriction"]["restricted"])
        self.assertEqual(give["effective_restriction"]["reasons"], ["legacy_rules"])
        self.assertEqual(self._row_restricted(self._commands_page(), "give"), "1")

    def test_active_legacy_channel_restriction_remains_restricted_under_policy(self):
        self._seed_access_policy(GUILD_A, "give", "everyone")
        self._seed_legacy_restriction(
            GUILD_A, "give", "disabled_channels", ["700000000000000001"]
        )
        give = self._access_payload()["give"]
        self.assertTrue(give["legacy_active_restricted"])
        self.assertEqual(give["effective_restriction"]["reasons"], ["legacy_rules"])

    def test_policy_combined_with_applicable_legacy_restriction(self):
        self._seed_access_policy(
            GUILD_A, "give", "roles", role_ids=[ROLE_MGR]
        )
        self._seed_legacy_restriction(
            GUILD_A, "give", "enabled_channels", ["700000000000000001"]
        )
        give = self._access_payload()["give"]
        self.assertTrue(give["legacy_active_restricted"])
        self.assertEqual(
            give["effective_restriction"]["reasons"],
            ["policy_roles", "legacy_rules"],
        )

    def test_removing_policy_restores_legacy_allowlist_restriction(self):
        self._seed_legacy_restriction(GUILD_A, "give", "enabled_roles", [ROLE_MOD])
        # No policy: the legacy allowlist is authoritative and restricts.
        give = self._access_payload()["give"]
        self.assertTrue(give["effective_restriction"]["restricted"])
        self.assertEqual(give["effective_restriction"]["reasons"], ["legacy_rules"])
        # Saving a policy supersedes it...
        self._seed_access_policy(GUILD_A, "give", "everyone")
        give = self._access_payload()["give"]
        self.assertFalse(give["effective_restriction"]["restricted"])
        # ...and removing the policy restores the allowlist restriction.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "DELETE FROM command_access_policies "
                "WHERE guild_id=? AND command_name='give'",
                (GUILD_A,),
            )
            conn.commit()
        finally:
            conn.close()
        give = self._access_payload()["give"]
        self.assertTrue(give["effective_restriction"]["restricted"])
        self.assertEqual(give["effective_restriction"]["reasons"], ["legacy_rules"])

    def test_everyone_policy_overrides_default_without_hiding_it(self):
        """An explicit Everyone policy is honoured, and the default stays visible."""
        self._seed_access_policy(GUILD_A, "kick", "everyone", command_id=CMD_KICK_ID)
        fake_get, fake_put, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            cli, headers = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=GUILD_A
            )
            body = cli.get("/api/commands/access", headers=headers).get_json()
        kick = next(c for c in body["commands"] if c["command_name"] == "kick")
        self.assertEqual(kick["stored_policy"]["access_mode"], "everyone")
        # The Discord default is still reported (never erased)...
        self.assertEqual(kick["default_member_permissions"], "0")
        # ...and the explicit Everyone policy overrides it for effective access.
        self.assertFalse(kick["effective_restriction"]["restricted"])
        # The browser still renders the default, marked as overridden.
        template = (
            Path(__file__).resolve().parents[1]
            / "dashboard/templates/manage/commands.html"
        ).read_text()
        self.assertIn("(overridden by the saved policy)", template)

    def test_effective_access_unconditional_accounts_for_runtime_permission_gates(self):
        """``effective_access_unconditional`` means no runtime gate at all.

        A visibility policy can make ``@everyone`` eligible, but a command that
        still requires a Discord permission (category C) is never reported as
        unconditional. This pins the field's semantics so a saved Everyone
        policy on /kick is not misread as unconditional access, and so a
        stored policy is not mistaken for Discord's live effective state.
        """
        self._seed_access_policy(GUILD_A, "kick", "everyone", command_id=CMD_KICK_ID)
        self._seed_access_policy(GUILD_A, "balance", "everyone", command_id=CMD_BALANCE_ID)
        live = [
            {
                "id": CMD_KICK_ID, "application_id": APP_ID, "guild_id": str(GUILD_A),
                "permissions": [{"id": str(GUILD_A), "type": 1, "permission": True}],
            },
            {
                "id": CMD_BALANCE_ID, "application_id": APP_ID, "guild_id": str(GUILD_A),
                "permissions": [{"id": str(GUILD_A), "type": 1, "permission": True}],
            },
        ]
        fake_get, fake_put, _, _ = self._mock_discord_router(guild_perms_payload=live)
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            cli, headers = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=GUILD_A
            )
            body = cli.get("/api/commands/access", headers=headers).get_json()
        by_name = {c["command_name"]: c for c in body["commands"]}

        # /kick still requires Kick Members at runtime, so it is not unconditional
        # even though the Everyone policy makes it visible to everyone.
        self.assertFalse(by_name["kick"]["effective_access_unconditional"])
        self.assertEqual(
            by_name["kick"]["effective_restriction_reasons"],
            ["required_discord_permissions"],
        )
        self.assertEqual(by_name["kick"]["sync_status"], "in_sync")
        self.assertFalse(by_name["kick"]["effective_restriction"]["restricted"])

        # /balance has no runtime permission gate, so the Everyone policy is unconditional.
        self.assertTrue(by_name["balance"]["effective_access_unconditional"])
        self.assertEqual(by_name["balance"]["effective_restriction_reasons"], [])
        self.assertEqual(by_name["balance"]["sync_status"], "in_sync")

        # Without the live @everyone overwrite, Discord's '0' default restricts
        # /balance even though the stored policy says everyone.
        fake_get2, fake_put2, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fake_get2), patch.object(
            dcp._req, "put", side_effect=fake_put2
        ):
            cli2, headers2 = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=GUILD_A
            )
            body2 = cli2.get("/api/commands/access?refresh=1", headers=headers2).get_json()
        balance2 = next(c for c in body2["commands"] if c["command_name"] == "balance")
        self.assertFalse(balance2["effective_access_unconditional"])
        self.assertEqual(balance2["sync_status"], "discord_drift")
        self.assertIn(
            "default_member_permissions_restricted",
            balance2["effective_restriction_reasons"],
        )
        # The stored-policy view still reports the saved Everyone policy as unrestricted.
        self.assertFalse(balance2["effective_restriction"]["restricted"])

    def test_effective_restriction_is_guild_specific(self):
        self._seed_access_policy(GUILD_A, "give", "administrators")
        fake_get, fake_put, _, _ = self._mock_discord_router()
        with patch.object(dcp._req, "get", side_effect=fake_get), patch.object(
            dcp._req, "put", side_effect=fake_put
        ):
            cli_a, hdr_a = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=GUILD_A
            )
            cli_b, hdr_b = self._new_authed_client(
                user_id=ADMIN_USER_ID, guild_id=GUILD_B
            )
            a = cli_a.get("/api/commands/access", headers=hdr_a).get_json()
            b = cli_b.get("/api/commands/access", headers=hdr_b).get_json()
        give_a = next(c for c in a["commands"] if c["command_name"] == "give")
        give_b = next(c for c in b["commands"] if c["command_name"] == "give")
        self.assertEqual(
            give_a["effective_restriction"]["reasons"], ["policy_administrators"]
        )
        self.assertFalse(give_b["effective_restriction"]["restricted"])

        page_a = self._commands_page(GUILD_A)
        page_b = self._commands_page(GUILD_B)
        self.assertEqual(self._row_restricted(page_a, "give"), "1")
        self.assertEqual(self._row_restricted(page_b, "give"), "0")

    def _seed_access_policy_unchecked(self, guild_id, command_name, mode, role_ids_json):
        """Insert a policy row the schema CHECK would normally reject.

        ``PRAGMA ignore_check_constraints=ON`` reproduces a legacy or altered
        database that holds an access mode outside the supported set, which the
        runtime policy gate denies even though the dashboard used to trust it.
        """
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("PRAGMA ignore_check_constraints=ON")
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode,
                     role_ids_json, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, '2026-12-05T00:00:00+00:00')
                """,
                (guild_id, command_name, CMD_GIVE_ID, mode, role_ids_json, ADMIN_USER_ID),
            )
            conn.commit()
        finally:
            conn.close()

    def test_unknown_stored_mode_fails_closed_in_render_and_access_api(self):
        """A stored mode the runtime gate denies must never read as unrestricted."""
        self._seed_access_policy_unchecked(GUILD_A, "give", "bogus", "[]")

        page = self._commands_page(GUILD_A)
        self.assertEqual(self._row_restricted(page, "give"), "1")
        self.assertIn("Saved policy not enforced by Discord", page)

        by_name = self._access_payload(GUILD_A)
        self.assertEqual(
            by_name["give"]["effective_restriction"],
            {"restricted": True, "reasons": ["stored_policy_invalid"]},
        )

    def test_malformed_stored_role_payload_is_never_unrestricted(self):
        """Role payloads the runtime gate rejects fail closed in both surfaces."""
        # Unparseable JSON for a ``roles`` policy.
        self._seed_access_policy_unchecked(GUILD_A, "give", "roles", "not-json")
        page = self._commands_page(GUILD_A)
        self.assertEqual(self._row_restricted(page, "give"), "1")
        by_name = self._access_payload(GUILD_A)
        self.assertEqual(
            by_name["give"]["effective_restriction"]["reasons"],
            ["stored_policy_invalid"],
        )

        # A structurally valid role list that the runtime still rejects because
        # ``everyone`` must carry no roles.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "DELETE FROM command_access_policies WHERE guild_id=? AND command_name=?",
                (GUILD_A, "give"),
            )
            conn.commit()
        finally:
            conn.close()
        self._seed_access_policy_unchecked(
            GUILD_A, "give", "everyone", json.dumps([ROLE_MEMBER])
        )
        page = self._commands_page(GUILD_A)
        self.assertEqual(self._row_restricted(page, "give"), "1")
        by_name = self._access_payload(GUILD_A)
        self.assertEqual(
            by_name["give"]["effective_restriction"]["reasons"],
            ["stored_policy_invalid"],
        )

    def test_valid_everyone_policy_with_empty_roles_is_unrestricted(self):
        """The fail-closed rule must not over-apply to a policy runtime accepts."""
        self._seed_access_policy(GUILD_A, "give", "everyone", role_ids=[])

        page = self._commands_page(GUILD_A)
        self.assertEqual(self._row_restricted(page, "give"), "0")
        # The rendered saved-mode attribute must stay the plain mode string.
        self.assertEqual(page.count('data-access-saved-mode="everyone"'), 1)
        by_name = self._access_payload(GUILD_A)
        self.assertEqual(
            by_name["give"]["effective_restriction"],
            {"restricted": False, "reasons": []},
        )

    def test_invalid_command_id_is_sync_metadata_not_a_runtime_rejection(self):
        """A malformed discord_command_id must not be reported as a runtime denial.

        The runtime policy gate never reads ``discord_command_id``; the parser's
        generic ``valid`` flag covers it, so the dashboard must key the
        fail-closed rule on the mode and role payload instead.
        """
        self._seed_access_policy(
            GUILD_A, "give", "administrators", command_id="not-a-snowflake"
        )
        page = self._commands_page(GUILD_A)
        self.assertEqual(self._row_restricted(page, "give"), "1")
        by_name = self._access_payload(GUILD_A)
        self.assertEqual(
            by_name["give"]["effective_restriction"],
            {"restricted": True, "reasons": ["policy_administrators"]},
        )

    def test_locked_and_legacy_restrictions_are_unchanged(self):
        """The fail-closed flag must not alter locked categories or legacy rules."""
        helper = dcp.compute_effective_restriction
        # Locked category A/B still report their own reason, not the new one.
        self.assertEqual(
            helper(policy_kind="excluded", stored_policy_rejected_by_runtime=True)[
                "reasons"
            ],
            ["locked_permanent"],
        )
        self.assertEqual(
            helper(
                policy_kind="admin_locked",
                locked_mode="administrators",
                stored_policy_rejected_by_runtime=True,
            )["reasons"],
            ["locked_administrators"],
        )
        # Legacy rules remain restrictions and combine with the new reason.
        r = helper(stored_policy_rejected_by_runtime=True, legacy_restricted=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(
            r["reasons"], ["stored_policy_invalid", "legacy_rules"]
        )
        r = helper(stored_policy_rejected_by_runtime=True, legacy_owner_only=True)
        self.assertEqual(
            r["reasons"], ["stored_policy_invalid", "legacy_owner_only"]
        )
        # The dashboard's locked baseline is unaffected.
        locked = self._locked_ab_count()
        self.assertEqual(self._restricted_count(self._commands_page()), locked)

    def test_stored_policy_predicate_matches_runtime_gate_validation(self):
        """The dashboard predicate must agree with the real runtime gate.

        For a guild owner the gate returns True exactly when the row's mode and
        role payload pass validation, so this compares the fail-closed predicate
        against :func:`utils.command_gating._evaluate_access_policy_gate` over a
        matrix of stored rows.
        """
        owner = SimpleNamespace(id=GUILD_OWNER_ID)
        cases = [
            ("everyone", "[]"),
            ("everyone", json.dumps([ROLE_MEMBER])),
            ("administrators", "[]"),
            ("administrators", json.dumps([ROLE_ADMIN])),
            ("roles", json.dumps([ROLE_MEMBER])),
            ("roles", "[]"),
            ("roles", json.dumps([ROLE_MEMBER, ROLE_MOD])),
            ("roles", json.dumps([str(GUILD_A)])),
            ("roles", json.dumps([ROLE_MEMBER, ROLE_MEMBER])),
            ("roles", "not-json"),
            ("roles", json.dumps([True])),
            ("roles", json.dumps([None])),
            ("roles", json.dumps(["123456789012345678901"])),
            ("roles", json.dumps(["-1"])),
            ("roles", json.dumps([str(ROLE_MEMBER)] * 100)),
            ("bogus", "[]"),
            (None, "[]"),
            ("roles", json.dumps([int(ROLE_MEMBER)])),
            ("roles", json.dumps([1.5])),
            ("roles", "null"),
            ("roles", json.dumps({"id": ROLE_MEMBER})),
        ]
        for mode, raw in cases:
            with self.subTest(mode=mode, raw=raw):
                runtime_allowed, _ = command_gating._evaluate_access_policy_gate(
                    {"access_mode": mode, "role_ids_json": raw},
                    guild_id=GUILD_A,
                    member=owner,
                    member_role_ids=set(),
                    has_member_roles=False,
                    guild_owner_id=GUILD_OWNER_ID,
                )
                self.assertEqual(
                    dcp._stored_policy_rejected_by_runtime(mode, raw, GUILD_A),
                    not runtime_allowed,
                )

    def test_unregistered_catalog_entries_are_not_restricted_by_a_discord_policy(self):
        page = self._commands_page()
        for cmd in ("daily", "shop"):
            self.assertIsNone(self._row_restricted(page, cmd), "Retired slash entries must not be rendered")
        self.assertEqual(self._row_restricted(page, "afk"), "0")
        for cmd in ("dev_leave_guild", "level_reconcile", "xp_rollback"):
            self.assertEqual(self._row_restricted(page, cmd), "1")
        self.assertIn("Not a Discord slash command", page)

    def test_settings_save_echoes_access_policy_mode_for_restricted_chip(self):
        """Saving unrelated settings must not lose the Restricted chip."""
        self._seed_access_policy(GUILD_A, "give", "administrators")
        cli, headers = self._new_authed_client(user_id=ADMIN_USER_ID, guild_id=GUILD_A)
        resp = cli.post(
            "/api/commands/settings/give",
            json={"aliases": ["gift"]},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, resp.get_json())
        body = resp.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["access_policy_mode"], "administrators")
        self.assertTrue(body["access_policy_managed"])

    def test_commands_dashboard_renders_backend_error_contract(self):
        """The page's frontend contracts are generated from the backend."""
        page = self._commands_page()
        self.assertIn("access_policy_mode", page)
        self.assertIn("effective_restriction", page)
        match = re.search(r'window\.__ACCESS_ERROR_MESSAGES__\s*=\s*(\{.*?\});', page, re.S)
        self.assertIsNotNone(match, "rendered error contract missing")
        rendered = json.loads(match.group(1))
        self.assertEqual(
            set(rendered.keys()),
            set(dcp.COMMAND_ACCESS_USER_MESSAGES.keys()),
        )
        for code in ("app_level_conflict", "oauth_step_up_required", "command_access_conflict"):
            self.assertIn(code, rendered)
            self.assertTrue(rendered[code].strip())
        eff_match = re.search(
            r"window\.__EFFECTIVE_RESTRICTION_REASON_LABELS__\s*=\s*(\{.*?\});", page, re.S
        )
        self.assertIsNotNone(eff_match, "rendered effective-reason labels missing")
        self.assertEqual(
            json.loads(eff_match.group(1)),
            dcp.EFFECTIVE_RESTRICTION_REASON_LABELS,
        )

    # ── owner_only / legacy owner-only restriction ───────────────────────────

    def test_owner_only_is_a_restriction_in_the_shared_effective_model(self):
        """owner_only gates runtime even with an authoritative policy.

        ``utils.command_gating.evaluate_toggle_row`` checks ``owner_only`` before
        the access-policy gate, so it is a live restriction. The Restricted
        statistic/filter/chip must therefore include it, without double-counting
        the command as two restricted entries.
        """
        helper = dcp.compute_effective_restriction
        labels = dcp.restriction_reason_labels

        # Standalone legacy owner-only toggle.
        r = helper(legacy_owner_only=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Server owner only"])

        # An authoritative policy does not remove the owner-only gate.
        r = helper(stored_mode="everyone", legacy_owner_only=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Server owner only"])

        r = helper(stored_mode="roles", legacy_owner_only=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Selected roles", "Server owner only"])

        # It composes with legacy deny rules without collapsing into one reason.
        r = helper(legacy_restricted=True, legacy_owner_only=True)
        self.assertTrue(r["restricted"])
        self.assertEqual(
            labels(r["reasons"]),
            ["Legacy role/channel rules", "Server owner only"],
        )

        # Non-Discord rows: the same rule still applies, and is still excluded
        # from the Discord Restricted statistic by the caller.
        r = helper(
            policy_kind="retired",
            registered_slash_command=False,
            legacy_owner_only=True,
        )
        self.assertTrue(r["restricted"])
        self.assertEqual(labels(r["reasons"]), ["Server owner only"])

        # No toggle -> no restriction.
        self.assertFalse(helper(legacy_owner_only=False)["restricted"])
        self.assertFalse(helper(stored_mode="everyone")["restricted"])

    def test_owner_only_restriction_is_reported_and_counted_consistently(self):
        """Dashboard row, Restricted stat and filter all reflect owner_only."""
        conn = sqlite3.connect(self.db_path)
        try:
            # give: saved policy makes it restricted; owner_only adds a reason.
            self._seed_access_policy(GUILD_A, "give", "everyone")
            conn.execute(
                "INSERT INTO command_toggles "
                "(guild_id, command_name, enabled, owner_only, updated_at) "
                "VALUES (?, 'give', 1, 1, CURRENT_TIMESTAMP)",
                (GUILD_A,),
            )
            conn.commit()
            # kick: only the legacy owner-only toggle restricts it.
            conn.execute(
                "INSERT INTO command_toggles "
                "(guild_id, command_name, enabled, owner_only, updated_at) "
                "VALUES (?, 'kick', 1, 1, CURRENT_TIMESTAMP)",
                (GUILD_A,),
            )
            conn.commit()
        finally:
            conn.close()

        page = self._commands_page()
        self.assertEqual(self._row_restricted(page, "give"), "1")
        self.assertEqual(self._row_restricted(page, "kick"), "1")
        self.assertIn("Server owner only", page)
        self.assertNotIn("unknown classification", page)

        registered = re.findall(
            r'id="cmd-[^"]+"[^>]*data-discord-command="(\d)"[^>]*data-restricted="(\d)"',
            page,
        )
        expected = sum(
            1 for discord, flag in registered if discord == "1" and flag == "1"
        )
        self.assertEqual(self._restricted_count(page), expected)

        payload = self._access_payload()
        kick = payload["kick"]
        self.assertTrue(kick["effective_restriction"]["restricted"])
        self.assertIn(
            "legacy_owner_only", kick["effective_restriction"]["reasons"]
        )
        self.assertTrue(kick["legacy_owner_only"])

    def test_policy_and_sync_labels_render_without_raw_codes(self):
        """User-facing label contracts cover every classification/sync value."""
        page = self._commands_page()
        kind_match = re.search(
            r"window\.__POLICY_KIND_LABELS__\s*=\s*(\{.*?\});", page, re.S
        )
        sync_match = re.search(
            r"window\.__SYNC_STATUS_LABELS__\s*=\s*(\{.*?\});", page, re.S
        )
        inherited_match = re.search(
            r"window\.__INHERITED_RESTRICTION_LABELS__\s*=\s*(\{.*?\});", page, re.S
        )
        self.assertIsNotNone(kind_match)
        self.assertIsNotNone(sync_match)
        self.assertIsNotNone(inherited_match)
        self.assertEqual(json.loads(kind_match.group(1)), dcp.POLICY_KIND_LABELS)
        self.assertEqual(json.loads(sync_match.group(1)), dcp.SYNC_STATUS_LABELS)
        self.assertEqual(
            json.loads(inherited_match.group(1)),
            dcp.INHERITED_RESTRICTION_LABELS,
        )
        # Every classification/sync value has a label; none is left raw.
        for kind in dcp.POLICY_KIND_LABELS:
            self.assertTrue(dcp.POLICY_KIND_LABELS[kind].strip(), kind)
        for status in dcp.SYNC_STATUS_LABELS:
            self.assertTrue(dcp.SYNC_STATUS_LABELS[status].strip(), status)
        self.assertIn("role_denied", dcp.INHERITED_RESTRICTION_LABELS)

        # The label maps must cover exactly the values the backend can emit.
        emitted_kinds = {
            dcp.classify_slash_command(name)["policy_kind"]
            for name in (
                "give", "kick", "addcoins", "backup_now", "afk", "daily",
                "Report Message", "boostcolor", "never_registered_cmd",
            )
        }
        emitted_kinds.add(
            dcp.classify_slash_command(
                "Report Message", command_type=2
            )["policy_kind"]
        )
        self.assertEqual(emitted_kinds, set(dcp.POLICY_KIND_LABELS))
        self.assertEqual(
            {
                "unconfigured",
                "invalid_stored_policy",
                "command_re_registered",
                "discord_drift",
                "in_sync",
                "command_renamed",
                "command_deleted_or_unavailable",
            },
            set(dcp.SYNC_STATUS_LABELS),
        )
        self.assertEqual(
            {
                "everyone_denied",
                "role_denied",
                "user_denied",
                "all_channels_denied",
                "channel_denied",
                "channel_allowed",
            },
            set(dcp.INHERITED_RESTRICTION_LABELS),
        )


_REAL_COMMAND_CACHE = None


def _real_command_map():
    """Map slash command name -> the real ``app_commands.Command`` object.

    Loads only the cog modules that define slash commands. The permission
    requirement under test lives on these objects
    (``@app_commands.checks.has_permissions``), so reading them directly is what
    makes the drift guard below behavioural rather than a source-text check.
    """
    global _REAL_COMMAND_CACHE
    if _REAL_COMMAND_CACHE is not None:
        return _REAL_COMMAND_CACHE

    import importlib

    from discord import app_commands as ac

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cogs_dir = os.path.join(repo_root, "cogs")
    module_names = set()
    for fn in sorted(os.listdir(cogs_dir)):
        if not fn.endswith(".py") or fn.startswith("_"):
            continue
        path = os.path.join(cogs_dir, fn)
        try:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "command"
            ):
                module_names.add("cogs." + fn[:-3])
                break

    found = {}
    for module_name in sorted(module_names):
        try:
            mod = importlib.import_module(module_name)
        except Exception:
            continue
        for attr in dir(mod):
            obj = getattr(mod, attr)
            if not isinstance(obj, type):
                continue
            for attr2 in dir(obj):
                try:
                    candidate = getattr(obj, attr2)
                except Exception:
                    continue
                if isinstance(candidate, ac.Command) and candidate.name not in found:
                    found[candidate.name] = candidate
    _REAL_COMMAND_CACHE = found
    return found


class RequiredDiscordPermissionEnforcementTests(_BasePhase2TestCase):
    """Category C commands must enforce their declared Discord permission.

    The requirement is enforced by the command itself
    (``@app_commands.checks.has_permissions(...)``): discord.py runs it on every
    slash invocation, and the alias runner re-applies the parent command's
    checks. These tests prove the requirement holds regardless of the saved
    Everyone / Selected-Roles policy, that holding a selected role cannot bypass
    it, and that Administrators and the guild owner keep access.
    """

    COMMAND = "kick"

    # ── helpers ────────────────────────────────────────────────────────

    def _member(self, uid, *, permissions=None, role_ids=(), all_permissions=False):
        if all_permissions:
            perms = discord.Permissions.all()
        elif permissions is not None:
            perms = permissions
        else:
            perms = discord.Permissions.none()
        roles = [
            SimpleNamespace(id=int(rid), permissions=SimpleNamespace(administrator=False))
            for rid in role_ids
        ]
        return SimpleNamespace(id=int(uid), roles=roles, guild_permissions=perms)

    def _seed_policy(self, mode, role_ids=None):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO command_access_policies
                    (guild_id, command_name, discord_command_id, access_mode,
                     role_ids_json, updated_by, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, '2026-12-05T00:00:00+00:00')
                """,
                (
                    GUILD_A,
                    self.COMMAND,
                    CMD_KICK_ID,
                    mode,
                    json.dumps([str(rid) for rid in (role_ids or [])]),
                    ADMIN_USER_ID,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _seed_toggle(
        self,
        *,
        enabled=1,
        owner_only=0,
        disabled_roles=None,
        enabled_channels=None,
        disabled_channels=None,
    ):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO command_toggles
                    (guild_id, command_name, enabled, enabled_roles, allowed_roles,
                     disabled_roles, enabled_channels, disabled_channels,
                     cooldown_seconds, owner_only)
                VALUES (?, ?, ?, '[]', '[]', ?, ?, ?, 0, ?)
                """,
                (
                    GUILD_A,
                    self.COMMAND,
                    enabled,
                    json.dumps(disabled_roles or []),
                    json.dumps(enabled_channels or []),
                    json.dumps(disabled_channels or []),
                    owner_only,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _run_full_invocation(
        self, command_name, member, *, channel_id=1001, guild_id=GUILD_A
    ):
        """End-to-end verdict for slash and alias: gate AND command checks.

        Returns ``(slash_ok, alias_ok)`` where each is ``True`` only when the
        dashboard gate *and* the command's own Discord-permission check both
        pass — i.e. the callback would actually run.
        """
        from main import NeroCommandTree
        from cogs.command_aliases import AliasGateError, CommandAliases, _run_slash_checks
        from discord.ext import commands

        real_commands = _real_command_map()

        async def _exec():
            intents = discord.Intents.none()
            bot = commands.Bot(command_prefix="!", intents=intents, tree_cls=NeroCommandTree)
            try:
                guild_ns = SimpleNamespace(
                    id=guild_id,
                    owner_id=GUILD_OWNER_ID,
                    unavailable=False,
                    roles=[1],
                )
                bot._connection._guilds[guild_id] = guild_ns
                itx = SimpleNamespace(
                    id=int(time.time() * 1_000_000) & 0x7FFFFFFFFFFFFFFF,
                    type=discord.InteractionType.application_command,
                    client=bot,
                    guild_id=guild_id,
                    guild=guild_ns,
                    _integration_owners={0: guild_id},
                    user=member,
                    channel_id=channel_id,
                    permissions=member.guild_permissions,
                    command=SimpleNamespace(qualified_name=command_name, name=command_name),
                    response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()),
                    followup=SimpleNamespace(send=AsyncMock()),
                )

                # Slash path: tree gate first, then the command's own checks.
                slash_ok = bool(await bot.tree.interaction_check(itx))
                if slash_ok:
                    cmd = real_commands.get(command_name)
                    if cmd is None:
                        slash_ok = False
                    else:
                        try:
                            slash_ok = bool(await cmd._check_can_run(itx))
                        except Exception:
                            slash_ok = False

                # Alias path: same gate, then the parent command's checks.
                cog = object.__new__(CommandAliases)
                gate_fn = cog._make_gate(command_name)
                ctx = SimpleNamespace(
                    bot=bot,
                    guild=guild_ns,
                    author=member,
                    channel=SimpleNamespace(id=channel_id),
                )
                alias_ok = False
                try:
                    alias_ok = bool(await gate_fn(ctx))
                except AliasGateError:
                    alias_ok = False
                if alias_ok:
                    cmd = real_commands.get(command_name)
                    if cmd is None:
                        alias_ok = False
                    else:
                        alias_interaction = SimpleNamespace(
                            user=member,
                            guild=guild_ns,
                            channel=ctx.channel,
                            channel_id=channel_id,
                            permissions=member.guild_permissions,
                            response=SimpleNamespace(),
                            followup=SimpleNamespace(),
                            message=None,
                            command=cmd,
                        )
                        alias_ok, _ = await _run_slash_checks(
                            list(getattr(cmd, "checks", None) or []), alias_interaction
                        )
                return slash_ok, alias_ok
            finally:
                await bot.close()

        return dash_app.run_async(_exec())

    # ── 1/2. Everyone policy ───────────────────────────────────────────

    def test_everyone_policy_allows_only_members_with_the_permission(self) -> None:
        self._seed_policy("everyone")
        with_perm = self._member(
            REGULAR_USER_ID, permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS)
        )
        without_perm = self._member(REGULAR_USER_ID, permissions=discord.Permissions.none())

        self.assertEqual(self._run_full_invocation(self.COMMAND, with_perm), (True, True))
        self.assertEqual(self._run_full_invocation(self.COMMAND, without_perm), (False, False))

    # ── 3/4/5. Selected-roles policy ───────────────────────────────────

    def test_selected_role_member_with_permission_is_allowed(self) -> None:
        self._seed_policy("roles", role_ids=[int(ROLE_MOD)])
        member = self._member(
            REGULAR_USER_ID,
            permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS),
            role_ids=[int(ROLE_MOD)],
        )
        self.assertEqual(self._run_full_invocation(self.COMMAND, member), (True, True))

    def test_selected_role_member_without_permission_is_denied(self) -> None:
        self._seed_policy("roles", role_ids=[int(ROLE_MEMBER)])
        member = self._member(
            REGULAR_USER_ID,
            permissions=discord.Permissions.none(),
            role_ids=[int(ROLE_MEMBER)],
        )
        self.assertEqual(self._run_full_invocation(self.COMMAND, member), (False, False))

    def test_selected_role_cannot_bypass_the_permission(self) -> None:
        self._seed_policy("roles", role_ids=[int(ROLE_MOD)])
        # Holds the selected role but not the Discord permission.
        role_without_perm = self._member(
            REGULAR_USER_ID,
            permissions=discord.Permissions.none(),
            role_ids=[int(ROLE_MOD)],
        )
        # Holds the Discord permission but not the selected role.
        perm_without_role = self._member(
            REGULAR_USER_ID,
            permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS),
            role_ids=[int(ROLE_MEMBER)],
        )
        self.assertEqual(
            self._run_full_invocation(self.COMMAND, role_without_perm), (False, False)
        )
        self.assertEqual(
            self._run_full_invocation(self.COMMAND, perm_without_role), (False, False)
        )

    # ── 6/7. Administrator and guild owner ─────────────────────────────

    def test_administrator_and_guild_owner_keep_access(self) -> None:
        self._seed_policy("everyone")
        administrator = self._member(ADMIN_USER_ID, all_permissions=True)
        guild_owner = self._member(GUILD_OWNER_ID, all_permissions=True)
        self.assertEqual(self._run_full_invocation(self.COMMAND, administrator), (True, True))
        self.assertEqual(self._run_full_invocation(self.COMMAND, guild_owner), (True, True))

    # ── 8. owner_only ──────────────────────────────────────────────────

    def test_owner_only_blocks_everyone_but_the_guild_owner(self) -> None:
        self._seed_policy("everyone")
        self._seed_toggle(owner_only=1)
        guild_owner = self._member(GUILD_OWNER_ID, all_permissions=True)
        administrator = self._member(ADMIN_USER_ID, all_permissions=True)
        with_perm_non_owner = self._member(
            REGULAR_USER_ID, permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS)
        )
        self.assertEqual(self._run_full_invocation(self.COMMAND, guild_owner), (True, True))
        self.assertEqual(self._run_full_invocation(self.COMMAND, administrator), (False, False))
        self.assertEqual(
            self._run_full_invocation(self.COMMAND, with_perm_non_owner), (False, False)
        )

    # ── 9. disabled + denied roles / channels ──────────────────────────

    def test_disabled_command_blocks_everyone_including_admins(self) -> None:
        self._seed_policy("everyone")
        self._seed_toggle(enabled=0)
        administrator = self._member(ADMIN_USER_ID, all_permissions=True)
        guild_owner = self._member(GUILD_OWNER_ID, all_permissions=True)
        self.assertEqual(self._run_full_invocation(self.COMMAND, administrator), (False, False))
        self.assertEqual(self._run_full_invocation(self.COMMAND, guild_owner), (False, False))

    def test_denied_roles_and_channels_block_even_with_the_permission(self) -> None:
        self._seed_policy("everyone")
        self._seed_toggle(disabled_roles=[int(ROLE_MOD)], disabled_channels=[1001])
        with_perm_and_role = self._member(
            REGULAR_USER_ID,
            permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS),
            role_ids=[int(ROLE_MOD)],
        )
        with_perm_other_channel = self._member(
            REGULAR_USER_ID, permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS)
        )
        self.assertEqual(
            self._run_full_invocation(self.COMMAND, with_perm_and_role), (False, False)
        )
        self.assertEqual(
            self._run_full_invocation(self.COMMAND, with_perm_other_channel, channel_id=1001),
            (False, False),
        )
        self.assertEqual(
            self._run_full_invocation(self.COMMAND, with_perm_other_channel, channel_id=9999),
            (True, True),
        )

    # ── 10. alias parity ───────────────────────────────────────────────

    def test_alias_and_slash_verdicts_match_across_policies(self) -> None:
        self._seed_policy("everyone")
        with_perm = self._member(
            REGULAR_USER_ID, permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS)
        )
        without_perm = self._member(REGULAR_USER_ID, permissions=discord.Permissions.none())
        for member in (with_perm, without_perm):
            slash_ok, alias_ok = self._run_full_invocation(self.COMMAND, member)
            self.assertEqual(slash_ok, alias_ok)

    # ── 11. missing / invalid classification metadata ──────────────────

    def test_missing_or_invalid_metadata_does_not_disable_enforcement(self) -> None:
        """Enforcement is intrinsic to the command, not read from the dashboard.

        The dashboard's ``required_discord_permissions`` metadata is a
        *declaration* used for display and sync; the runtime check lives on the
        command. Corrupting or removing that metadata therefore cannot open a
        hole — the command still refuses a member without the permission.
        """
        self._seed_policy("everyone")
        without_perm = self._member(REGULAR_USER_ID, permissions=discord.Permissions.none())
        with_perm = self._member(
            REGULAR_USER_ID, permissions=discord.Permissions(dcp.PERM_KICK_MEMBERS)
        )

        corrupted = {
            "command_name": self.COMMAND,
            "category": "C",
            "policy_kind": "delegable_with_permissions",
            "configurable": True,
            "allowed_modes": list(dcp.VALID_ACCESS_MODES),
            "locked_mode": None,
            "required_discord_permissions": "not-a-list",
            "permission_note": None,
            "caveats": [],
        }
        with patch.object(dcp, "classify_slash_command", return_value=corrupted):
            self.assertEqual(
                self._run_full_invocation(self.COMMAND, without_perm), (False, False)
            )
            self.assertEqual(
                self._run_full_invocation(self.COMMAND, with_perm), (True, True)
            )

    def test_unclassified_command_fails_closed_at_the_default_gate(self) -> None:
        """With no policy row, a command the classifier cannot place is denied."""
        unclassified = {
            "command_name": self.COMMAND,
            "category": "U",
            "policy_kind": "unclassified_locked",
            "configurable": False,
            "allowed_modes": [],
            "locked_mode": None,
            "required_discord_permissions": [],
            "permission_note": None,
            "caveats": [],
        }
        administrator = self._member(ADMIN_USER_ID, all_permissions=True)
        with patch.object(dcp, "classify_slash_command", return_value=unclassified):
            self.assertEqual(
                self._run_full_invocation(self.COMMAND, administrator), (False, False)
            )

    # ── drift guard: metadata matches the registered command checks ────

    def test_classification_metadata_matches_registered_command_checks(self) -> None:
        """Every category C command must carry the check its metadata declares.

        The dashboard tells members "you must also hold the Discord X permission
        at runtime". If a command's ``has_permissions`` check and
        ``CATEGORY_C_REQUIRED_PERMISSIONS`` drift apart, that statement becomes
        a lie in one direction or the other. This asserts they agree for all
        classified commands.
        """
        real_commands = _real_command_map()
        self.assertTrue(set(dcp.CATEGORY_C_REQUIRED_PERMISSIONS).issubset(real_commands))

        async def _verdict(cmd, perm_value):
            interaction = SimpleNamespace(
                permissions=discord.Permissions(perm_value),
                user=SimpleNamespace(id=REGULAR_USER_ID),
                guild=SimpleNamespace(id=GUILD_A, owner_id=GUILD_OWNER_ID),
                guild_id=GUILD_A,
                channel_id=1001,
                response=SimpleNamespace(is_done=lambda: False),
                followup=SimpleNamespace(),
            )
            try:
                return bool(await cmd._check_can_run(interaction))
            except Exception:
                return False

        async def _sweep():
            problems = []
            for command_name, flags in sorted(dcp.CATEGORY_C_REQUIRED_PERMISSIONS.items()):
                cmd = real_commands[command_name]
                required = 0
                for flag in flags:
                    required |= int(dcp.PERMISSION_METADATA[flag]["int_bit"])
                if await _verdict(cmd, 0):
                    problems.append((command_name, "allowed without the permission"))
                if not await _verdict(cmd, required):
                    problems.append((command_name, "denied with exactly the required permission"))
                if not await _verdict(cmd, discord.Permissions.all().value):
                    problems.append((command_name, "denied with all permissions"))
            return problems

        self.assertEqual(dash_app.run_async(_sweep()), [])


if __name__ == "__main__":
    unittest.main()
