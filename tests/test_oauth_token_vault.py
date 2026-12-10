"""Phase 1 tests: Encrypted server-side Discord OAuth2 token vault & step-up OAuth.

Uses a strictly isolated temporary SQLite file created before importing
``database`` or ``dashboard.app`` so no inherited environment variable can ever
touch production or staging databases.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from cryptography.fernet import Fernet, InvalidToken

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="nero_oauth_vault_test_")
_TEST_DB = os.path.join(_TMP_DIR, "isolated_vault_test.db")
_PRIMARY_KEY = Fernet.generate_key().decode("ascii")
_SECONDARY_KEY = Fernet.generate_key().decode("ascii")

# Force complete DB & secret isolation BEFORE importing project modules.
os.environ["NERO_ENVIRONMENT"] = "production"
os.environ["OWNER_ID"] = "999999999999999000"
os.environ["DATABASE_PATH"] = _TEST_DB
os.environ["PRODUCTION_DATABASE_PATH"] = _TEST_DB
os.environ["STAGING_DATABASE_PATH"] = _TEST_DB
os.environ["SECRET_KEY"] = "unit-test-flask-secret-key-not-for-prod-0123456789"
os.environ["DISCORD_CLIENT_ID"] = "123456789012345678"
os.environ["DISCORD_CLIENT_SECRET"] = "unit-test-discord-client-secret"
os.environ["DISCORD_REDIRECT_URI"] = "https://dashboard.example.test/callback"
os.environ["DASHBOARD_DEMO_LOGIN"] = "0"
os.environ["DASHBOARD_FORCE_HTTP"] = "1"
os.environ["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = _PRIMARY_KEY

import database  # noqa: E402
import utils.db_config as db_config  # noqa: E402
import dashboard.app as dash_app  # noqa: E402
from dashboard import auth as dash_auth  # noqa: E402
from dashboard import oauth_vault  # noqa: E402
from dashboard.utils.async_utils import run_async  # noqa: E402

assert os.path.abspath(database.DB_PATH) == os.path.abspath(_TEST_DB)
assert os.path.abspath(db_config.DB_PATH) == os.path.abspath(_TEST_DB)


def tearDownModule():
    shutil.rmtree(_TMP_DIR, ignore_errors=True)


def _decode_flask_cookie_payload(cookie_header: str) -> dict:
    """Decode the JSON payload segment of a signed Flask session cookie."""
    for part in cookie_header.split(";"):
        part = part.strip()
        if part.startswith("session="):
            raw_val = part[len("session="):]
            compressed = raw_val.startswith(".")
            if compressed:
                import zlib
                b64 = raw_val[1:].split(".", 1)[0]
                padded = b64 + "=" * (-len(b64) % 4)
                return json.loads(zlib.decompress(base64.urlsafe_b64decode(padded)))
            b64 = raw_val.split(".", 1)[0]
            padded = b64 + "=" * (-len(b64) % 4)
            return json.loads(base64.urlsafe_b64decode(padded))
    return {}


class TestPhase1OAuthTokenVault(unittest.TestCase):
    GUILD_ID = 777000111222333444
    OWNER_USER_ID = 888000111222333001
    ADMIN_USER_ID = 888000111222333002
    MOD_USER_ID = 888000111222333003
    OTHER_USER_ID = 888000111222333999

    def setUp(self):
        os.environ["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = _PRIMARY_KEY
        os.environ["NERO_ENVIRONMENT"] = "production"
        os.environ["DASHBOARD_DEMO_LOGIN"] = "0"
        database.DB_PATH = _TEST_DB
        db_config.DB_PATH = _TEST_DB
        dash_app.DB_PATH = _TEST_DB
        dash_app.app.config.update(TESTING=True)

        # Reset rate-limit buckets and wipe relevant tables cleanly inside isolated temp DB.
        dash_app._rate_limit_buckets.clear()
        run_async(database.init_db())
        # Dashboard grants now require the same atomic installation/lease proof
        # as the developer bypass; model that prerequisite in this fixture.
        run_async(database.record_bot_guild_join(
            self.GUILD_ID, "OAuth test guild", None,
            owner_id=self.OWNER_USER_ID))
        run_async(database.restore_bot_sync_state())
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute("DELETE FROM dashboard_oauth_tokens")
            conn.execute("DELETE FROM dashboard_users")
            conn.commit()
            conn.executemany(
                """
                INSERT INTO dashboard_users (guild_id, user_id, permission_level, enabled)
                VALUES (?, ?, ?, 1)
                """,
                [
                    (self.GUILD_ID, self.OWNER_USER_ID, "owner"),
                    (self.GUILD_ID, self.ADMIN_USER_ID, "admin"),
                    (self.GUILD_ID, self.MOD_USER_ID, "moderator"),
                ],
            )
            conn.commit()

    def _fetch_db_row(self, oauth_session_id: str) -> dict | None:
        with sqlite3.connect(_TEST_DB) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM dashboard_oauth_tokens WHERE oauth_session_id = ?",
                (oauth_session_id,),
            ).fetchone()
            return dict(row) if row else None

    # ── 1. Schema & Plaintext-Never-Stored Invariants ────────────────────────

    def test_schema_columns_and_index_created_idempotently(self):
        run_async(database.init_db())  # second run must be cleanly idempotent
        with sqlite3.connect(_TEST_DB) as conn:
            cols = {
                row[1]: row[2]
                for row in conn.execute("PRAGMA table_info(dashboard_oauth_tokens)").fetchall()
            }
            indexes = {
                row[1]
                for row in conn.execute("PRAGMA index_list(dashboard_oauth_tokens)").fetchall()
            }
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }

        self.assertEqual(
            set(cols.keys()),
            {
                "oauth_session_id",
                "user_id",
                "encrypted_access_token",
                "encrypted_refresh_token",
                "scopes",
                "token_expires_at",
                "session_expires_at",
                "updated_at",
            },
        )
        self.assertIn("idx_oauth_tokens_session_exp", indexes)
        # Phase 1/1.1 verifies its own vault schema independently; forbidden table must never exist.
        self.assertIn("dashboard_oauth_tokens", tables)
        self.assertNotIn("discord_registered_commands", tables)

    def test_encryption_roundtrip_and_zero_plaintext_at_rest(self):
        raw_access = "discord_access_secret_token_alpha_991122"
        raw_refresh = "discord_refresh_secret_token_omega_334455"
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token=raw_access,
            refresh_token=raw_refresh,
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 86400,
        )

        row = self._fetch_db_row(sid)
        self.assertIsNotNone(row)
        self.assertNotEqual(row["encrypted_access_token"], raw_access)
        self.assertNotEqual(row["encrypted_refresh_token"], raw_refresh)
        self.assertNotIn(raw_access, row["encrypted_access_token"])
        self.assertNotIn(raw_refresh, row["encrypted_refresh_token"])

        # Verify raw SQLite database file + WAL contain zero plaintext token bytes.
        for candidate_file in (_TEST_DB, f"{_TEST_DB}-wal"):
            if os.path.exists(candidate_file):
                with open(candidate_file, "rb") as fp:
                    blob = fp.read()
                self.assertNotIn(raw_access.encode("utf-8"), blob)
                self.assertNotIn(raw_refresh.encode("utf-8"), blob)

        outcome = oauth_vault.get_valid_oauth_token(sid, self.OWNER_USER_ID)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.access_token, raw_access)
        self.assertNotIn(raw_access, repr(outcome))
        self.assertNotIn(raw_access, str(outcome))
        self.assertIn("<REDACTED>", repr(outcome))

    # ── 2. MultiFernet Key Rotation & Fail-Closed Config ─────────────────────

    def test_multifernet_key_rotation_decrypts_old_and_encrypts_new_with_primary(self):
        os.environ["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = _SECONDARY_KEY
        sid_old = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="legacy_key_access_token",
            refresh_token="legacy_key_refresh_token",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 86400,
        )

        # Rotate keys: new primary first, old secondary retained.
        os.environ["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = f"{_PRIMARY_KEY},{_SECONDARY_KEY}"

        loaded_old = oauth_vault.get_valid_oauth_token(sid_old, self.OWNER_USER_ID)
        self.assertTrue(loaded_old.ok)
        self.assertEqual(loaded_old.access_token, "legacy_key_access_token")

        # New writes must encrypt strictly with _PRIMARY_KEY (#0).
        sid_new = oauth_vault.store_oauth_tokens(
            user_id=self.ADMIN_USER_ID,
            access_token="rotated_primary_access",
            refresh_token="rotated_primary_refresh",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 86400,
        )
        new_row = self._fetch_db_row(sid_new)
        primary_fernet = Fernet(_PRIMARY_KEY.encode("ascii"))
        secondary_fernet = Fernet(_SECONDARY_KEY.encode("ascii"))
        self.assertEqual(
            primary_fernet.decrypt(new_row["encrypted_access_token"].encode("ascii")).decode("utf-8"),
            "rotated_primary_access",
        )
        with self.assertRaises(InvalidToken):
            secondary_fernet.decrypt(new_row["encrypted_access_token"].encode("ascii"))

    def test_missing_or_malformed_encryption_keys_fail_closed_in_production(self):
        client = dash_app.app.test_client()
        bad_key_secret = "not-a-valid-fernet-key-secret-value"

        for bad_value in ("", "   ", " , ", bad_key_secret, f"{_PRIMARY_KEY},{bad_key_secret}"):
            with patch.dict(os.environ, {"DASHBOARD_TOKEN_ENCRYPTION_KEYS": bad_value}):
                with self.assertRaises(oauth_vault.TokenVaultConfigError) as ctx:
                    oauth_vault.store_oauth_tokens(
                        user_id=self.OWNER_USER_ID,
                        access_token="never_persisted_token",
                        refresh_token="never_persisted_refresh",
                        scopes="identify guilds",
                        expires_in=3600,
                        session_expires_at=time.time() + 3600,
                    )
                self.assertNotIn(bad_key_secret, str(ctx.exception))
                self.assertNotIn(_PRIMARY_KEY, str(ctx.exception))

                r_login = client.get("/discord_login")
                self.assertEqual(r_login.status_code, 302)
                cb_state = parse_qs(urlparse(r_login.headers["Location"]).query)["state"][0]
                with patch("dashboard.app.exchange_code") as mock_exchange:
                    resp = client.get(f"/callback?code=valid_code&state={cb_state}")
                    self.assertEqual(resp.status_code, 503)
                    mock_exchange.assert_not_called()
                body_text = resp.get_data(as_text=True)
                self.assertNotIn(bad_key_secret, body_text)

                owner_client = dash_app.app.test_client()
                with owner_client.session_transaction() as sess:
                    sess["user"] = {"id": str(self.OWNER_USER_ID), "username": "Owner", "avatar": None}
                    sess["expires_at"] = time.time() + 3600
                    sess["guild_id"] = self.GUILD_ID
                r_stepup = owner_client.get("/auth/discord/command-permissions")
                self.assertEqual(r_stepup.status_code, 503)
                self.assertNotIn(bad_key_secret, r_stepup.get_data(as_text=True))

        # Confirm zero fallback rows were persisted.
        with sqlite3.connect(_TEST_DB) as conn:
            count = conn.execute("SELECT COUNT(*) FROM dashboard_oauth_tokens").fetchone()[0]
        self.assertEqual(count, 0)

    def test_dashboard_daemon_entrypoint_exits_nonzero_when_keys_missing(self):
        env = os.environ.copy()
        env.pop("DASHBOARD_TOKEN_ENCRYPTION_KEYS", None)
        env["NERO_ENVIRONMENT"] = "production"
        env["DASHBOARD_DEMO_LOGIN"] = "0"
        env["DATABASE_PATH"] = _TEST_DB
        env["PRODUCTION_DATABASE_PATH"] = _TEST_DB
        proc = subprocess.run(
            [sys.executable, os.path.join(_REPO_ROOT, "dashboard", "app.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("DASHBOARD_TOKEN_ENCRYPTION_KEYS", proc.stdout + proc.stderr)

    # ── 3. User & Session Binding ────────────────────────────────────────────

    def test_token_cannot_be_loaded_under_different_user_or_unknown_session(self):
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="owner_bound_token",
            refresh_token="owner_bound_refresh",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 3600,
        )

        wrong_user = oauth_vault.get_valid_oauth_token(sid, self.OTHER_USER_ID)
        self.assertFalse(wrong_user.ok)
        self.assertEqual(wrong_user.status, "user_mismatch")
        self.assertIsNone(wrong_user.access_token)
        # Owner's token record must remain untouched after another user's mismatch.
        self.assertIsNotNone(self._fetch_db_row(sid))

        unknown_sid = oauth_vault.get_valid_oauth_token("nonexistent_session_id", self.OWNER_USER_ID)
        self.assertFalse(unknown_sid.ok)
        self.assertEqual(unknown_sid.status, "missing")

    # ── 4. Normal OAuth Flow & Cookie Hygiene ────────────────────────────────

    def test_normal_login_stores_encrypted_vault_token_and_keeps_cookie_clean(self):
        client = dash_app.app.test_client()
        # Simulate pre-existing legacy cookie token to verify upgrade scrubs it.
        with client.session_transaction() as sess:
            sess["access_token"] = "stale_legacy_cookie_token"

        login_resp = client.get("/discord_login?remember=1")
        self.assertEqual(login_resp.status_code, 302)
        parsed = urlparse(login_resp.headers["Location"])
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["scope"], ["identify guilds"])
        state = qs["state"][0]

        fake_access = "fresh_oauth_access_token_xyz"
        fake_refresh = "fresh_oauth_refresh_token_xyz"
        with patch("dashboard.app.exchange_code", return_value={
            "access_token": fake_access,
            "refresh_token": fake_refresh,
            "expires_in": 604800,
            "scope": "identify guilds",
        }), patch("dashboard.app.fetch_discord_user", return_value={
            "id": str(self.OWNER_USER_ID),
            "username": "OwnerUser",
            "avatar": None,
        }):
            cb_resp = client.get(f"/callback?code=valid_code&state={state}")

        self.assertEqual(cb_resp.status_code, 302)
        self.assertTrue(cb_resp.headers["Location"].endswith("/server-select"))

        set_cookie = "\n".join(cb_resp.headers.getlist("Set-Cookie"))
        self.assertNotIn(fake_access, set_cookie)
        self.assertNotIn(fake_refresh, set_cookie)
        self.assertNotIn(_PRIMARY_KEY, set_cookie)
        cookie_payload = _decode_flask_cookie_payload(set_cookie)
        self.assertIn("oauth_session_id", cookie_payload)
        self.assertNotIn("access_token", cookie_payload)
        self.assertNotIn("refresh_token", cookie_payload)

        with client.session_transaction() as sess:
            oauth_sid = sess.get("oauth_session_id")
            self.assertIsNotNone(oauth_sid)
            self.assertNotIn("access_token", sess)
            self.assertTrue(sess.get("remember_me"))

        row = self._fetch_db_row(oauth_sid)
        self.assertIsNotNone(row)
        self.assertEqual(row["user_id"], self.OWNER_USER_ID)
        self.assertEqual(row["scopes"], "identify guilds")
        self.assertNotIn(row["encrypted_access_token"], set_cookie)

        # Verify server discovery uses the decrypted vault token seamlessly.
        seen_tokens: list[str] = []

        def _fake_fetch_guilds(tok: str):
            seen_tokens.append(tok)
            return dash_auth.GuildDiscoveryList([
                {"id": str(self.GUILD_ID), "name": "Test Guild", "owner": True, "permissions": "8"}
            ])

        with patch("dashboard.app.fetch_discord_guilds", side_effect=_fake_fetch_guilds), \
             patch("dashboard.auth.fetch_bot_guilds_full", return_value=dash_auth.GuildDiscoveryList([
                 {"id": str(self.GUILD_ID), "name": "Test Guild"}
             ])):
            srv_resp = client.get("/api/user/servers")
        self.assertEqual(srv_resp.status_code, 200)
        self.assertEqual(seen_tokens, [fake_access])

    # ── 5. Step-Up OAuth Flow (/auth/discord/command-permissions) ────────────

    def _seed_authenticated_session(
        self,
        client,
        *,
        user_id: int,
        guild_id: int | None,
        scopes: str = "identify guilds",
        csrf_token: str = "preserved_csrf_token_abc123",
    ) -> str:
        sid = oauth_vault.store_oauth_tokens(
            user_id=user_id,
            access_token=f"initial_access_{user_id}",
            refresh_token=f"initial_refresh_{user_id}",
            scopes=scopes,
            expires_in=3600,
            session_expires_at=time.time() + 86400,
        )
        with client.session_transaction() as sess:
            sess["user"] = {"id": str(user_id), "username": f"u_{user_id}", "avatar": None}
            sess["expires_at"] = time.time() + 86400
            sess["remember_me"] = False
            sess["csrf_token"] = csrf_token
            sess["oauth_session_id"] = sid
            if guild_id is not None:
                sess["guild_id"] = guild_id
                sess["guild_name"] = "Preserved Guild"
        return sid

    def test_step_up_requires_auth_guild_and_owner_permission(self):
        anon_client = dash_app.app.test_client()
        r_anon = anon_client.get("/auth/discord/command-permissions")
        self.assertEqual(r_anon.status_code, 302)
        self.assertIn("/login", r_anon.headers["Location"])

        no_guild_client = dash_app.app.test_client()
        self._seed_authenticated_session(no_guild_client, user_id=self.OWNER_USER_ID, guild_id=None)
        r_no_guild = no_guild_client.get("/auth/discord/command-permissions")
        self.assertEqual(r_no_guild.status_code, 302)
        self.assertIn("/server-select", r_no_guild.headers["Location"])

        for unauth_uid in (self.MOD_USER_ID, self.ADMIN_USER_ID, self.OTHER_USER_ID):
            c = dash_app.app.test_client()
            self._seed_authenticated_session(c, user_id=unauth_uid, guild_id=self.GUILD_ID)
            r = c.get("/auth/discord/command-permissions")
            self.assertEqual(r.status_code, 403)

    def test_step_up_success_state_single_use_and_context_preservation(self):
        client = dash_app.app.test_client()
        initial_sid = self._seed_authenticated_session(
            client,
            user_id=self.OWNER_USER_ID,
            guild_id=self.GUILD_ID,
            csrf_token="csrf_must_survive_stepup",
        )

        start_resp = client.get("/auth/discord/command-permissions")
        self.assertEqual(start_resp.status_code, 302)
        qs = parse_qs(urlparse(start_resp.headers["Location"]).query)
        self.assertEqual(
            qs["scope"],
            ["identify guilds applications.commands.permissions.update"],
        )
        state = qs["state"][0]

        upgraded_access = "stepup_Bearer_token_cmd_perms"
        upgraded_refresh = "stepup_Refresh_token_cmd_perms"
        with patch("dashboard.app.exchange_code", return_value={
            "access_token": upgraded_access,
            "refresh_token": upgraded_refresh,
            "expires_in": 604800,
            "scope": "identify guilds applications.commands.permissions.update",
        }), patch("dashboard.app.fetch_discord_user", return_value={
            "id": str(self.OWNER_USER_ID),
            "username": "OwnerUser",
            "avatar": None,
        }):
            cb_resp = client.get(f"/callback?code=stepup_code&state={state}")

        self.assertEqual(cb_resp.status_code, 302)
        self.assertTrue(cb_resp.headers["Location"].endswith("/commands"))

        with client.session_transaction() as sess:
            new_sid = sess.get("oauth_session_id")
            self.assertNotEqual(new_sid, initial_sid)
            self.assertEqual(sess.get("guild_id"), self.GUILD_ID)
            self.assertEqual(sess.get("guild_name"), "Preserved Guild")
            self.assertEqual(sess.get("csrf_token"), "csrf_must_survive_stepup")
            self.assertNotIn("access_token", sess)

        # Previous lower-scope row replaced; new row carries upgraded scope.
        self.assertIsNone(self._fetch_db_row(initial_sid))
        with dash_app.app.test_request_context():
            with client.session_transaction() as sess_copy:
                saved_sess = dict(sess_copy)
            for k, v in saved_sess.items():
                dash_app.session[k] = v
            priv = dash_auth.require_privileged_oauth_token()
            self.assertTrue(priv.ok)
            self.assertEqual(priv.access_token, upgraded_access)

        # Replaying the consumed state must fail (single-use state).
        with patch("dashboard.app.exchange_code") as mock_replay_exchange:
            replay_resp = client.get(f"/callback?code=replayed_code&state={state}")
            self.assertEqual(replay_resp.status_code, 403)
            mock_replay_exchange.assert_not_called()

    def test_step_up_rejects_invalid_state_insufficient_scope_cancel_and_cross_user_mismatch(self):
        # Case A: invalid state during active step-up -> 403, zero code exchange.
        client_bad_state = dash_app.app.test_client()
        orig_sid_a = self._seed_authenticated_session(
            client_bad_state, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        client_bad_state.get("/auth/discord/command-permissions")

        with patch("dashboard.app.exchange_code") as mock_exchange:
            r_bad = client_bad_state.get("/callback?code=abc&state=forged_state")
            self.assertEqual(r_bad.status_code, 403)
            mock_exchange.assert_not_called()
        self.assertIsNotNone(self._fetch_db_row(orig_sid_a))

        # Case B: Discord user mismatch on /callback -> 403, attacker token rejected,
        # initiating user's session & vault token preserved.
        client_mismatch = dash_app.app.test_client()
        orig_sid_b = self._seed_authenticated_session(
            client_mismatch, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        start_b = client_mismatch.get("/auth/discord/command-permissions")
        state_b = parse_qs(urlparse(start_b.headers["Location"]).query)["state"][0]

        with patch("dashboard.app.exchange_code", return_value={
            "access_token": "attacker_discord_access_token",
            "refresh_token": "attacker_discord_refresh_token",
            "expires_in": 604800,
            "scope": "identify guilds applications.commands.permissions.update",
        }), patch("dashboard.app.fetch_discord_user", return_value={
            "id": str(self.OTHER_USER_ID),
            "username": "DifferentDiscordAccount",
            "avatar": None,
        }):
            r_mismatch = client_mismatch.get(f"/callback?code=mismatch_code&state={state_b}")

        self.assertEqual(r_mismatch.status_code, 403)
        with client_mismatch.session_transaction() as sess:
            self.assertEqual(sess["user"]["id"], str(self.OWNER_USER_ID))
            self.assertEqual(sess["oauth_session_id"], orig_sid_b)
        still_valid = oauth_vault.get_valid_oauth_token(orig_sid_b, self.OWNER_USER_ID)
        self.assertTrue(still_valid.ok)
        self.assertEqual(still_valid.access_token, f"initial_access_{self.OWNER_USER_ID}")

        # Case C: Discord returns insufficient scope -> 403, existing vault preserved.
        client_missing_scope = dash_app.app.test_client()
        orig_sid_c = self._seed_authenticated_session(
            client_missing_scope, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        start_c = client_missing_scope.get("/auth/discord/command-permissions")
        state_c = parse_qs(urlparse(start_c.headers["Location"]).query)["state"][0]
        with patch("dashboard.app.exchange_code", return_value={
            "access_token": "downgraded_scope_token",
            "refresh_token": "downgraded_scope_refresh",
            "expires_in": 604800,
            "scope": "identify guilds",
        }):
            r_scope = client_missing_scope.get(f"/callback?code=ok_code&state={state_c}")
        self.assertEqual(r_scope.status_code, 403)
        self.assertIsNotNone(self._fetch_db_row(orig_sid_c))

        # Case D: User cancels Discord consent (?error=access_denied) -> redirect /commands,
        # preserving active guild, CSRF token, and existing vault record.
        client_cancel = dash_app.app.test_client()
        orig_sid_d = self._seed_authenticated_session(
            client_cancel,
            user_id=self.OWNER_USER_ID,
            guild_id=self.GUILD_ID,
            csrf_token="csrf_after_cancel",
        )
        start_d = client_cancel.get("/auth/discord/command-permissions")
        state_d = parse_qs(urlparse(start_d.headers["Location"]).query)["state"][0]
        r_cancel = client_cancel.get(f"/callback?error=access_denied&state={state_d}")
        self.assertEqual(r_cancel.status_code, 302)
        self.assertTrue(r_cancel.headers["Location"].endswith("/commands"))
        with client_cancel.session_transaction() as sess:
            self.assertEqual(sess["guild_id"], self.GUILD_ID)
            self.assertEqual(sess["csrf_token"], "csrf_after_cancel")
            self.assertEqual(sess["oauth_session_id"], orig_sid_d)
        self.assertIsNotNone(self._fetch_db_row(orig_sid_d))

    # ── 6. Token Refresh, Rotation, Failure Handling, & Concurrency ──────────

    def test_expired_token_refreshes_and_rotates_both_tokens_atomically(self):
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_access_v1",
            refresh_token="refresh_v1",
            scopes="identify guilds applications.commands.permissions.update",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 120, sid),
            )
            conn.commit()
        before_row = self._fetch_db_row(sid)

        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "access_token": "rotated_access_v2",
            "refresh_token": "rotated_refresh_v2",
            "expires_in": 604800,
            "scope": "identify guilds applications.commands.permissions.update",
        }
        with patch("dashboard.oauth_vault.requests.post", return_value=mock_resp) as mock_post:
            outcome = oauth_vault.get_valid_oauth_token(
                sid,
                self.OWNER_USER_ID,
                required_scopes=oauth_vault.COMMAND_PERMISSIONS_OAUTH_SCOPES,
            )

        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.status, "refreshed")
        self.assertEqual(outcome.access_token, "rotated_access_v2")
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(mock_post.call_args.kwargs["data"]["refresh_token"], "refresh_v1")

        after_row = self._fetch_db_row(sid)
        self.assertGreater(after_row["updated_at"], before_row["updated_at"])
        self.assertEqual(
            oauth_vault.decrypt_token_value(after_row["encrypted_access_token"]),
            "rotated_access_v2",
        )
        self.assertEqual(
            oauth_vault.decrypt_token_value(after_row["encrypted_refresh_token"]),
            "rotated_refresh_v2",
        )

    def test_revoked_refresh_deletes_row_while_transient_error_preserves_refresh_token(self):
        # Transient 503 preserves stored refresh token for retry.
        sid_transient = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_access_transient",
            refresh_token="surviving_refresh_token",
            scopes="identify guilds",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 30, sid_transient),
            )
            conn.commit()

        resp_503 = MagicMock(status_code=503)
        with patch("dashboard.oauth_vault.requests.post", return_value=resp_503):
            transient_out = oauth_vault.get_valid_oauth_token(sid_transient, self.OWNER_USER_ID)
        self.assertFalse(transient_out.ok)
        self.assertEqual(transient_out.status, "refresh_transient_error")
        self.assertIsNotNone(self._fetch_db_row(sid_transient))

        # Revoked 400 invalid_grant invalidates row and requires re-auth.
        resp_400 = MagicMock(status_code=400)
        resp_400.json.return_value = {"error": "invalid_grant"}
        with patch("dashboard.oauth_vault._CROSS_PROCESS_REREAD_DELAYS", ()), \
             patch("dashboard.oauth_vault.requests.post", return_value=resp_400):
            revoked_out = oauth_vault.get_valid_oauth_token(sid_transient, self.OWNER_USER_ID)
        self.assertFalse(revoked_out.ok)
        self.assertEqual(revoked_out.status, "reauth_required")
        self.assertIsNone(self._fetch_db_row(sid_transient))

    def test_concurrent_thread_refreshes_coalesce_to_single_discord_http_call(self):
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_concurrent_access",
            refresh_token="concurrent_refresh_v1",
            scopes="identify guilds",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 60, sid),
            )
            conn.commit()

        http_calls = 0
        call_lock = threading.Lock()
        start_barrier = threading.Barrier(8)

        def _slow_discord_refresh(*_args, **_kwargs):
            nonlocal http_calls
            with call_lock:
                http_calls += 1
            time.sleep(0.05)
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "access_token": "coalesced_access_v2",
                "refresh_token": "coalesced_refresh_v2",
                "expires_in": 604800,
                "scope": "identify guilds",
            }
            return resp

        def _worker():
            start_barrier.wait(timeout=5)
            return oauth_vault.get_valid_oauth_token(sid, self.OWNER_USER_ID)

        with patch("dashboard.oauth_vault.requests.post", side_effect=_slow_discord_refresh):
            with ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(lambda _: _worker(), range(8)))

        self.assertEqual(http_calls, 1)
        for out in outcomes:
            self.assertTrue(out.ok)
            self.assertEqual(out.access_token, "coalesced_access_v2")
        # Idle per-session lock entry must be cleaned up when workers finish.
        self.assertNotIn(sid, oauth_vault._SESSION_LOCKS)

    def test_cross_process_refresh_race_recovers_via_sqlite_reread(self):
        """Simulate another OS worker winning Discord refresh rotation right before we get 400."""
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_crossproc_v1",
            refresh_token="shared_refresh_v1",
            scopes="identify guilds",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 90, sid),
            )
            conn.commit()

        def _losing_process_http(*_args, **_kwargs):
            # Another OS process simultaneously rotated the row in SQLite!
            with sqlite3.connect(_TEST_DB) as conn:
                conn.execute(
                    """
                    UPDATE dashboard_oauth_tokens
                    SET encrypted_access_token = ?,
                        encrypted_refresh_token = ?,
                        token_expires_at = ?,
                        updated_at = ?
                    WHERE oauth_session_id = ?
                    """,
                    (
                        oauth_vault.encrypt_token_value("winner_process_access_v2"),
                        oauth_vault.encrypt_token_value("winner_process_refresh_v2"),
                        int(time.time()) + 604800,
                        time.time_ns() + 10_000,
                        sid,
                    ),
                )
                conn.commit()
            resp = MagicMock(status_code=400)
            resp.json.return_value = {"error": "invalid_grant"}
            return resp

        with patch("dashboard.oauth_vault.requests.post", side_effect=_losing_process_http):
            out = oauth_vault.get_valid_oauth_token(sid, self.OWNER_USER_ID)

        self.assertTrue(out.ok)
        self.assertEqual(out.access_token, "winner_process_access_v2")
        self.assertIsNotNone(self._fetch_db_row(sid))

    # ── 7. Legacy Cookie Compatibility, Scope Gating, Logout & Expiry ────────

    def test_legacy_cookie_token_allows_discovery_only_never_privileged_ops(self):
        client = dash_app.app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = {"id": str(self.OWNER_USER_ID), "username": "LegacyOwner", "avatar": None}
            sess["expires_at"] = time.time() + 3600
            sess["csrf_token"] = "legacy_csrf"
            sess["access_token"] = "pre_deployment_cookie_token"

        seen: list[str] = []
        with patch("dashboard.app.fetch_discord_guilds", side_effect=lambda t: (seen.append(t), dash_auth.GuildDiscoveryList([]))[1]), \
             patch("dashboard.auth.fetch_bot_guilds_full", return_value=dash_auth.GuildDiscoveryList([])):
            r = client.get("/api/user/servers")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(seen, ["pre_deployment_cookie_token"])

        # Legacy cookie session MUST NOT satisfy require_privileged_oauth_token.
        with dash_app.app.test_request_context():
            dash_app.session["user"] = {"id": str(self.OWNER_USER_ID), "username": "LegacyOwner", "avatar": None}
            dash_app.session["expires_at"] = time.time() + 3600
            dash_app.session["access_token"] = "pre_deployment_cookie_token"
            priv = dash_auth.require_privileged_oauth_token()
            self.assertFalse(priv.ok)
            self.assertEqual(priv.status, "legacy_session_unprivileged")

        # Normal login vault token ("identify guilds" only) also fails privileged scope check.
        basic_sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="basic_vault_token",
            refresh_token="basic_vault_refresh",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 3600,
        )
        with dash_app.app.test_request_context():
            dash_app.session["user"] = {"id": str(self.OWNER_USER_ID), "username": "Owner", "avatar": None}
            dash_app.session["expires_at"] = time.time() + 3600
            dash_app.session["oauth_session_id"] = basic_sid
            priv_basic = dash_auth.require_privileged_oauth_token()
            self.assertFalse(priv_basic.ok)
            self.assertEqual(priv_basic.status, "insufficient_scope")

    def test_logout_expiry_and_remember_me_extension_sync_cleanly(self):
        # 1. Logout deletes active user's record, is idempotent, and cannot delete another user's row.
        other_sid = oauth_vault.store_oauth_tokens(
            user_id=self.OTHER_USER_ID,
            access_token="other_user_token",
            refresh_token="other_user_refresh",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 86400,
        )

        # Even if User A's cookie were tampered to carry User B's oauth_session_id,
        # User A's logout must NOT delete User B's token record.
        tampered_client = dash_app.app.test_client()
        with tampered_client.session_transaction() as sess:
            sess["user"] = {"id": str(self.OWNER_USER_ID), "username": "Owner", "avatar": None}
            sess["expires_at"] = time.time() + 3600
            sess["oauth_session_id"] = other_sid
        tampered_client.get("/logout")
        self.assertIsNotNone(self._fetch_db_row(other_sid))

        # Genuine owner logout deletes owner's record and tolerates repeated /logout.
        owner_client = dash_app.app.test_client()
        owner_sid = self._seed_authenticated_session(
            owner_client, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        self.assertIsNotNone(self._fetch_db_row(owner_sid))
        r1 = owner_client.get("/logout")
        r2 = owner_client.get("/logout")
        self.assertEqual(r1.status_code, 302)
        self.assertEqual(r2.status_code, 302)
        self.assertIsNone(self._fetch_db_row(owner_sid))

        # 2. Remember-me sliding session refresh extends vault session_expires_at.
        remember_client = dash_app.app.test_client()
        soon_exp = time.time() + 3600  # < 3 days remaining triggers extension
        rem_sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="rem_access",
            refresh_token="rem_refresh",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=soon_exp,
        )
        with remember_client.session_transaction() as sess:
            sess["user"] = {"id": str(self.OWNER_USER_ID), "username": "Owner", "avatar": None}
            sess["expires_at"] = soon_exp
            sess["remember_me"] = True
            sess["oauth_session_id"] = rem_sid

        with patch("dashboard.app.fetch_discord_guilds", return_value=dash_auth.GuildDiscoveryList([])), \
             patch("dashboard.auth.fetch_bot_guilds_full", return_value=dash_auth.GuildDiscoveryList([])):
            remember_client.get("/api/user/servers")

        extended_row = self._fetch_db_row(rem_sid)
        self.assertGreater(extended_row["session_expires_at"], int(soon_exp) + 86400 * 5)

        # 3. Expired session check (is_session_valid) purges expired vault record.
        exp_client = dash_app.app.test_client()
        exp_sid = self._seed_authenticated_session(
            exp_client, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        with exp_client.session_transaction() as sess:
            sess["expires_at"] = time.time() - 10
        r_exp = exp_client.get("/server-select")
        self.assertEqual(r_exp.status_code, 302)
        self.assertIn("/login", r_exp.headers["Location"])
        self.assertIsNone(self._fetch_db_row(exp_sid))

    # ── 8. Phase 1.1 Targeted Security & Concurrency Regression Tests ────────

    def test_h1_concurrent_session_expiry_sync_preserves_rotated_refresh_token(self):
        """H-1: sync_oauth_session_expiry during in-flight refresh must not drop rotated tokens."""
        initial_sess_exp = time.time() + 3600
        extended_sess_exp = time.time() + 604800
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_access_h1",
            refresh_token="single_use_refresh_v1",
            scopes="identify guilds applications.commands.permissions.update",
            expires_in=1,
            session_expires_at=initial_sess_exp,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 120, sid),
            )
            conn.commit()
        before_row = self._fetch_db_row(sid)

        # Verify sync_oauth_session_expiry alone never mutates updated_at.
        oauth_vault.sync_oauth_session_expiry(sid, self.OWNER_USER_ID, initial_sess_exp + 600)
        mid_row = self._fetch_db_row(sid)
        self.assertEqual(mid_row["updated_at"], before_row["updated_at"])

        def _discord_refresh_during_concurrent_expiry_sync(*_args, **_kwargs):
            oauth_vault.sync_oauth_session_expiry(sid, self.OWNER_USER_ID, extended_sess_exp)
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "access_token": "rotated_access_v2_h1",
                "refresh_token": "rotated_refresh_v2_h1",
                "expires_in": 604800,
                "scope": "identify guilds applications.commands.permissions.update",
            }
            return resp

        with patch(
            "dashboard.oauth_vault.requests.post",
            side_effect=_discord_refresh_during_concurrent_expiry_sync,
        ):
            outcome = oauth_vault.get_valid_oauth_token(
                sid,
                self.OWNER_USER_ID,
                required_scopes=oauth_vault.COMMAND_PERMISSIONS_OAUTH_SCOPES,
            )

        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.status, "refreshed")
        self.assertEqual(outcome.access_token, "rotated_access_v2_h1")

        persisted = self._fetch_db_row(sid)
        self.assertIsNotNone(persisted)
        self.assertGreater(persisted["updated_at"], before_row["updated_at"])
        self.assertGreaterEqual(persisted["session_expires_at"], int(extended_sess_exp))
        self.assertEqual(
            oauth_vault.decrypt_token_value(persisted["encrypted_access_token"]),
            "rotated_access_v2_h1",
        )
        self.assertEqual(
            oauth_vault.decrypt_token_value(persisted["encrypted_refresh_token"]),
            "rotated_refresh_v2_h1",
        )

    def test_h1_cas_retry_checks_refresh_ciphertext_and_never_overwrites_competing_rotation(self):
        """H-1: Guarded CAS retry succeeds only if refresh_token unchanged; never overwrites winner."""
        # Part A: Non-token updated_at bump still persists our rotated pair because
        # encrypted_refresh_token matches the pre-flight ciphertext.
        sid_meta = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_meta_v1",
            refresh_token="unchanged_refresh_v1",
            scopes="identify guilds",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 90, sid_meta),
            )
            conn.commit()

        def _bump_updated_at_without_rotating(*_args, **_kwargs):
            with sqlite3.connect(_TEST_DB) as conn:
                conn.execute(
                    "UPDATE dashboard_oauth_tokens SET updated_at = updated_at + 500 WHERE oauth_session_id = ?",
                    (sid_meta,),
                )
                conn.commit()
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "access_token": "retried_access_v2",
                "refresh_token": "retried_refresh_v2",
                "expires_in": 604800,
                "scope": "identify guilds",
            }
            return resp

        with patch("dashboard.oauth_vault.requests.post", side_effect=_bump_updated_at_without_rotating):
            out_meta = oauth_vault.get_valid_oauth_token(sid_meta, self.OWNER_USER_ID)
        self.assertTrue(out_meta.ok)
        self.assertEqual(out_meta.access_token, "retried_access_v2")
        self.assertEqual(
            oauth_vault.decrypt_token_value(self._fetch_db_row(sid_meta)["encrypted_refresh_token"]),
            "retried_refresh_v2",
        )

        # Part B: Genuine competing rotation changes encrypted_refresh_token -> loser MUST NOT
        # overwrite winner's token pair and instead returns winner's token.
        sid_race = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_race_v1",
            refresh_token="race_refresh_v1",
            scopes="identify guilds",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 90, sid_race),
            )
            conn.commit()

        def _competing_rotation_commits_first(*_args, **_kwargs):
            with sqlite3.connect(_TEST_DB) as conn:
                conn.execute(
                    """
                    UPDATE dashboard_oauth_tokens
                    SET encrypted_access_token = ?,
                        encrypted_refresh_token = ?,
                        token_expires_at = ?,
                        updated_at = ?
                    WHERE oauth_session_id = ?
                    """,
                    (
                        oauth_vault.encrypt_token_value("competing_winner_access"),
                        oauth_vault.encrypt_token_value("competing_winner_refresh"),
                        int(time.time()) + 604800,
                        time.time_ns() + 100_000,
                        sid_race,
                    ),
                )
                conn.commit()
            resp = MagicMock(status_code=200)
            resp.json.return_value = {
                "access_token": "stale_loser_access",
                "refresh_token": "stale_loser_refresh",
                "expires_in": 604800,
                "scope": "identify guilds",
            }
            return resp

        with patch("dashboard.oauth_vault.requests.post", side_effect=_competing_rotation_commits_first):
            out_race = oauth_vault.get_valid_oauth_token(sid_race, self.OWNER_USER_ID)

        self.assertTrue(out_race.ok)
        self.assertEqual(out_race.access_token, "competing_winner_access")
        race_row = self._fetch_db_row(sid_race)
        self.assertEqual(
            oauth_vault.decrypt_token_value(race_row["encrypted_access_token"]),
            "competing_winner_access",
        )
        self.assertEqual(
            oauth_vault.decrypt_token_value(race_row["encrypted_refresh_token"]),
            "competing_winner_refresh",
        )

    def test_m1_startup_preflight_blocks_bot_and_dashboard_db_init_until_key_is_valid(self):
        """M-1: Missing/invalid key aborts start.sh before main.py starts and before init_db()."""
        repo = Path(_REPO_ROOT)

        # 1. Direct `python dashboard/app.py` with missing or invalid key must exit before init_db().
        for idx, bad_key in enumerate((None, "malformed-not-fernet")):
            direct_db = os.path.join(_TMP_DIR, f"m1_direct_{idx}.db")
            env = os.environ.copy()
            if bad_key is None:
                env.pop("DASHBOARD_TOKEN_ENCRYPTION_KEYS", None)
            else:
                env["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = bad_key
            env["NERO_ENVIRONMENT"] = "production"
            env["DASHBOARD_DEMO_LOGIN"] = "0"
            env["DATABASE_PATH"] = direct_db
            env["PRODUCTION_DATABASE_PATH"] = direct_db
            proc = subprocess.run(
                [sys.executable, str(repo / "dashboard" / "app.py")],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(
                os.path.exists(direct_db),
                "dashboard/app.py ran init_db() before encryption preflight failed",
            )

        # 2. `start.sh` sandbox with real dashboard/oauth_vault.py + instrumented main.py/app.py.
        sup_root = Path(tempfile.mkdtemp(prefix="m1_start_sh_", dir=_TMP_DIR))
        app_dir = sup_root / "app"
        (app_dir / "dashboard").mkdir(parents=True)
        os.symlink(repo / "utils", app_dir / "utils")
        os.symlink(repo / "database.py", app_dir / "database.py")
        os.symlink(repo / "dashboard" / "oauth_vault.py", app_dir / "dashboard" / "oauth_vault.py")
        os.symlink(repo / "dashboard" / "utils", app_dir / "dashboard" / "utils")
        (app_dir / "dashboard" / "__init__.py").write_text("")
        (app_dir / "main.py").write_text(
            "import os, time\n"
            "open(os.environ['BOT_FLAG'], 'w').write('started')\n"
            "time.sleep(30)\n"
        )
        (app_dir / "dashboard" / "app.py").write_text(
            "import asyncio, os, sys, time\n"
            "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
            "import database\n"
            "asyncio.run(database.init_db())\n"
            "open(os.environ['DASH_FLAG'], 'w').write('started')\n"
            "time.sleep(30)\n"
        )

        venv_bin = str(Path(sys.executable).parent)
        for label, key_val in (("missing", None), ("invalid", "not-a-valid-fernet-key")):
            run_dir = sup_root / label
            run_dir.mkdir()
            db_file = run_dir / "nero.db"
            bot_flag = run_dir / "bot_started"
            dash_flag = run_dir / "dash_started"
            env = os.environ.copy()
            if key_val is None:
                env.pop("DASHBOARD_TOKEN_ENCRYPTION_KEYS", None)
            else:
                env["DASHBOARD_TOKEN_ENCRYPTION_KEYS"] = key_val
            env.update({
                "APP_DIR": str(app_dir),
                "PYTHONPATH": str(app_dir),
                "DATABASE_PATH": str(db_file),
                "OWNER_ID": "999999999999999000",
                "SECRET_KEY": "s" * 40,
                "DASHBOARD_DEMO_LOGIN": "0",
                "NERO_ENVIRONMENT": "production",
                "BOT_FLAG": str(bot_flag),
                "DASH_FLAG": str(dash_flag),
                "PATH": f"{venv_bin}:{env.get('PATH', '')}",
            })
            proc = subprocess.run(
                ["bash", str(repo / "start.sh")],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(bot_flag.exists(), f"bot started despite {label} encryption key")
            self.assertFalse(dash_flag.exists(), f"dashboard started despite {label} encryption key")
            with sqlite3.connect(str(db_file)) as conn:
                tables = {
                    r[0]
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
            self.assertNotIn("dashboard_oauth_tokens", tables)
            self.assertNotIn("dashboard_users", tables)

        # Demo-login escape hatch (DASHBOARD_DEMO_LOGIN=1) passes preflight without keys.
        demo_env = os.environ.copy()
        demo_env.pop("DASHBOARD_TOKEN_ENCRYPTION_KEYS", None)
        demo_env["DASHBOARD_DEMO_LOGIN"] = "1"
        demo_env["PYTHONPATH"] = str(app_dir)
        demo_proc = subprocess.run(
            [sys.executable, "-m", "dashboard.oauth_vault"],
            env=demo_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(demo_proc.returncode, 0)

        # 3. Valid key allows full start.sh startup flow (bot + dashboard launch, clean SIGTERM).
        ok_dir = sup_root / "valid"
        ok_dir.mkdir()
        ok_db = ok_dir / "nero.db"
        ok_bot = ok_dir / "bot_started"
        ok_dash = ok_dir / "dash_started"
        ok_env = os.environ.copy()
        ok_env.update({
            "APP_DIR": str(app_dir),
            "PYTHONPATH": str(app_dir),
            "DATABASE_PATH": str(ok_db),
            "OWNER_ID": "999999999999999000",
            "SECRET_KEY": "s" * 40,
            "DASHBOARD_DEMO_LOGIN": "0",
            "NERO_ENVIRONMENT": "production",
            "DASHBOARD_TOKEN_ENCRYPTION_KEYS": _PRIMARY_KEY,
            "BOT_FLAG": str(ok_bot),
            "DASH_FLAG": str(ok_dash),
            "PATH": f"{venv_bin}:{ok_env.get('PATH', '')}",
        })
        log_path = ok_dir / "start.log"
        with open(log_path, "w") as log_fp:
            live_proc = subprocess.Popen(
                ["bash", str(repo / "start.sh")],
                env=ok_env,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                deadline = time.time() + 15.0
                while time.time() < deadline and not (ok_bot.exists() and ok_dash.exists()):
                    if live_proc.poll() is not None:
                        break
                    time.sleep(0.05)
                log_fp.flush()
                log_text = log_path.read_text()
                self.assertTrue(
                    ok_bot.exists() and ok_dash.exists(),
                    f"valid key startup did not launch services:\n{log_text}",
                )
                live_proc.send_signal(signal.SIGTERM)
                self.assertEqual(live_proc.wait(timeout=20), 0, log_text)
            finally:
                if live_proc.poll() is None:
                    live_proc.kill()
                    live_proc.wait()

    def test_m2_refresh_error_classification_preserves_tokens_except_confirmed_invalid_grant(self):
        """M-2: Non-JSON 400/401, invalid_client, and unknown errors must preserve stored tokens."""
        sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="expired_m2_access",
            refresh_token="precious_m2_refresh",
            scopes="identify guilds",
            expires_in=1,
            session_expires_at=time.time() + 86400,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET token_expires_at = ? WHERE oauth_session_id = ?",
                (int(time.time()) - 60, sid),
            )
            conn.commit()

        non_json_400 = MagicMock(status_code=400)
        non_json_400.json.side_effect = ValueError("<html>400 Bad Request</html>")

        non_json_401 = MagicMock(status_code=401)
        non_json_401.json.side_effect = ValueError("Unauthorized")

        invalid_client_401 = MagicMock(status_code=401)
        invalid_client_401.json.return_value = {"error": "invalid_client"}

        unknown_oauth_400 = MagicMock(status_code=400)
        unknown_oauth_400.json.return_value = {"error": "temporarily_unavailable"}

        malformed_401 = MagicMock(status_code=401)
        malformed_401.json.return_value = ["unexpected", "list"]

        for mock_resp in (
            non_json_400,
            non_json_401,
            invalid_client_401,
            unknown_oauth_400,
            malformed_401,
        ):
            with patch("dashboard.oauth_vault._CROSS_PROCESS_REREAD_DELAYS", ()), \
                 patch("dashboard.oauth_vault.requests.post", return_value=mock_resp):
                out = oauth_vault.get_valid_oauth_token(sid, self.OWNER_USER_ID)
            self.assertFalse(out.ok)
            self.assertEqual(out.status, "refresh_transient_error")
            self.assertIsNotNone(self._fetch_db_row(sid))

        # Confirmed JSON 400 {"error": "invalid_grant"} MUST invalidate and delete the record.
        confirmed_revoked = MagicMock(status_code=400)
        confirmed_revoked.json.return_value = {"error": "invalid_grant"}
        with patch("dashboard.oauth_vault._CROSS_PROCESS_REREAD_DELAYS", ()), \
             patch("dashboard.oauth_vault.requests.post", return_value=confirmed_revoked):
            out_rev = oauth_vault.get_valid_oauth_token(sid, self.OWNER_USER_ID)
        self.assertFalse(out_rev.ok)
        self.assertEqual(out_rev.status, "reauth_required")
        self.assertIsNone(self._fetch_db_row(sid))

    def test_m3_oauth_state_ttl_and_guild_switch_prevent_stale_guild_restoration(self):
        """M-3: State expires after 600s; switching guilds clears flow and blocks stale callbacks."""
        guild_b = self.GUILD_ID + 1
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "INSERT INTO dashboard_users (guild_id, user_id, permission_level, enabled) VALUES (?, ?, 'owner', 1)",
                (guild_b, self.OWNER_USER_ID),
            )
            conn.commit()
        run_async(database.record_bot_guild_join(
            guild_b, "OAuth test guild B", None,
            owner_id=self.OWNER_USER_ID))
        run_async(database.restore_bot_sync_state())

        # 1. Expired step-up state (> 600s) is rejected without overwriting token or guild.
        client_ttl = dash_app.app.test_client()
        sid_ttl = self._seed_authenticated_session(
            client_ttl, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        r_start = client_ttl.get("/auth/discord/command-permissions")
        state_ttl = parse_qs(urlparse(r_start.headers["Location"]).query)["state"][0]
        with client_ttl.session_transaction() as sess:
            sess["oauth_issued_at"] = time.time() - (dash_auth.OAUTH_STATE_MAX_AGE_SECONDS + 5)

        with patch("dashboard.app.exchange_code") as mock_ex_ttl:
            r_exp = client_ttl.get(f"/callback?code=late_code&state={state_ttl}")
            self.assertEqual(r_exp.status_code, 403)
            mock_ex_ttl.assert_not_called()
        self.assertIsNotNone(self._fetch_db_row(sid_ttl))

        # Expired normal login state (> 600s) is also rejected.
        anon_ttl = dash_app.app.test_client()
        st_login = parse_qs(urlparse(anon_ttl.get("/discord_login").headers["Location"]).query)["state"][0]
        with anon_ttl.session_transaction() as sess:
            sess["oauth_issued_at"] = time.time() - 605
        with patch("dashboard.app.exchange_code") as mock_login_ex:
            r_login_exp = anon_ttl.get(f"/callback?code=late_login&state={st_login}")
            self.assertEqual(r_login_exp.status_code, 302)
            self.assertIn("/login", r_login_exp.headers["Location"])
            mock_login_ex.assert_not_called()

        # 2. Switching from Guild A to Guild B clears pending OAuth flow and rejects stale callback.
        client_sw = dash_app.app.test_client()
        sid_sw = self._seed_authenticated_session(
            client_sw,
            user_id=self.OWNER_USER_ID,
            guild_id=self.GUILD_ID,
            csrf_token="csrf_guild_switch",
        )
        r_sw_start = client_sw.get("/auth/discord/command-permissions")
        stale_state = parse_qs(urlparse(r_sw_start.headers["Location"]).query)["state"][0]

        with patch("dashboard.app.fetch_discord_guilds", return_value=dash_auth.GuildDiscoveryList([])), \
             patch("dashboard.auth.fetch_bot_guilds_full", return_value=dash_auth.GuildDiscoveryList([])):
            r_select = client_sw.post(
                f"/select-guild/{guild_b}",
                data={"csrf_token": "csrf_guild_switch"},
            )
        self.assertEqual(r_select.status_code, 302)

        with client_sw.session_transaction() as sess:
            self.assertEqual(sess.get("guild_id"), guild_b)
            self.assertNotIn("oauth_state", sess)
            self.assertNotIn("oauth_intent", sess)
            self.assertNotIn("oauth_preserve_guild_id", sess)

        with patch("dashboard.app.exchange_code") as mock_stale_ex:
            r_stale_cb = client_sw.get(f"/callback?code=stale_code&state={stale_state}")
            self.assertEqual(r_stale_cb.status_code, 403)
            mock_stale_ex.assert_not_called()

        with client_sw.session_transaction() as sess:
            self.assertEqual(sess.get("guild_id"), guild_b)
            self.assertEqual(sess.get("oauth_session_id"), sid_sw)
        self.assertIsNotNone(self._fetch_db_row(sid_sw))

        # 3. Even if session["guild_id"] changed without clearing flow keys, step-up callback
        # verifies active_gid == preserve_gid and rejects mismatch with 403.
        client_mismatch_gid = dash_app.app.test_client()
        sid_mg = self._seed_authenticated_session(
            client_mismatch_gid, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        st_mg = parse_qs(
            urlparse(client_mismatch_gid.get("/auth/discord/command-permissions").headers["Location"]).query
        )["state"][0]
        with client_mismatch_gid.session_transaction() as sess:
            sess["guild_id"] = guild_b
        with patch("dashboard.app.exchange_code") as mock_mg_ex:
            r_mg = client_mismatch_gid.get(f"/callback?code=mg_code&state={st_mg}")
            self.assertEqual(r_mg.status_code, 403)
            mock_mg_ex.assert_not_called()
        with client_mismatch_gid.session_transaction() as sess:
            self.assertEqual(sess.get("guild_id"), guild_b)
            self.assertEqual(sess.get("oauth_session_id"), sid_mg)

        # 4. Incomplete OAuth flow context (missing oauth_preserve_guild_id) is rejected.
        client_inc = dash_app.app.test_client()
        sid_inc = self._seed_authenticated_session(
            client_inc, user_id=self.OWNER_USER_ID, guild_id=self.GUILD_ID
        )
        st_inc = parse_qs(
            urlparse(client_inc.get("/auth/discord/command-permissions").headers["Location"]).query
        )["state"][0]
        with client_inc.session_transaction() as sess:
            sess.pop("oauth_preserve_guild_id", None)
        with patch("dashboard.app.exchange_code") as mock_inc_ex:
            r_inc = client_inc.get(f"/callback?code=inc_code&state={st_inc}")
            self.assertEqual(r_inc.status_code, 403)
            mock_inc_ex.assert_not_called()
        self.assertIsNotNone(self._fetch_db_row(sid_inc))

    def test_l1_create_session_clears_stale_oauth_session_id_and_non_ascii_ciphertext_fails_safely(self):
        """L-1: create_session drops prior oauth_session_id; non-ASCII ciphertext never 500s."""
        with dash_app.app.test_request_context():
            dash_app.session["oauth_session_id"] = "stale_previous_oauth_session_id"
            dash_app.session["access_token"] = "stale_legacy_access_token"
            dash_app.session["oauth_state"] = "stale_oauth_state"
            dash_auth.create_session(
                {"id": str(self.OWNER_USER_ID), "username": "FreshUser", "avatar": None}
            )
            self.assertNotIn("oauth_session_id", dash_app.session)
            self.assertNotIn("access_token", dash_app.session)
            self.assertNotIn("oauth_state", dash_app.session)

        # Malformed non-ASCII ciphertext in DB must return controlled decryption_failed, never 500.
        corrupt_sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="valid_before_corruption",
            refresh_token="valid_refresh_before_corruption",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 3600,
        )
        # Confirm valid ciphertext still decrypts normally first.
        valid_out = oauth_vault.get_valid_oauth_token(corrupt_sid, self.OWNER_USER_ID)
        self.assertTrue(valid_out.ok)
        self.assertEqual(valid_out.access_token, "valid_before_corruption")

        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET encrypted_access_token = ? WHERE oauth_session_id = ?",
                ("corrupted-non-ascii-\u2603-\u00ff-ciphertext", corrupt_sid),
            )
            conn.commit()

        corrupt_out = oauth_vault.get_valid_oauth_token(corrupt_sid, self.OWNER_USER_ID)
        self.assertFalse(corrupt_out.ok)
        self.assertEqual(corrupt_out.status, "decryption_failed")
        self.assertIsNone(self._fetch_db_row(corrupt_sid))

        # Also verify HTTP discovery route handles non-ASCII DB corruption cleanly without HTTP 500.
        corrupt_http_sid = oauth_vault.store_oauth_tokens(
            user_id=self.OWNER_USER_ID,
            access_token="valid_http_tok",
            refresh_token="valid_http_ref",
            scopes="identify guilds",
            expires_in=3600,
            session_expires_at=time.time() + 3600,
        )
        with sqlite3.connect(_TEST_DB) as conn:
            conn.execute(
                "UPDATE dashboard_oauth_tokens SET encrypted_refresh_token = ? WHERE oauth_session_id = ?",
                ("non-ascii-refresh-\U0001f525", corrupt_http_sid),
            )
            conn.commit()
        c_http = dash_app.app.test_client()
        with c_http.session_transaction() as sess:
            sess["user"] = {"id": str(self.OWNER_USER_ID), "username": "Owner", "avatar": None}
            sess["expires_at"] = time.time() + 3600
            sess["oauth_session_id"] = corrupt_http_sid
        with patch("dashboard.auth.fetch_bot_guilds_full", return_value=dash_auth.GuildDiscoveryList([])):
            r_http = c_http.get("/api/user/servers")
        self.assertEqual(r_http.status_code, 200)
        self.assertEqual(r_http.get_json()["user_discovery_status"], "missing_token")


if __name__ == "__main__":
    unittest.main()
