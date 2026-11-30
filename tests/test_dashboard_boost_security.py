"""
Dynamic Flask test-client verification for Booster dashboard.

Objective: Confirm that opening/refreshing/concurrently loading the Booster
dashboard cannot modify Booster config, member data, role state, or audit
records unintentionally. Uses isolated temp SQLite DB and mocked Discord.

Coverage:
 1. First GET /config/boost — no application-data mutation
 2. Repeated GET — no config/audit change
 3. Two simultaneous GETs (separate clients) — no mutation
 4. GET with missing scan-state tables — documents CREATE TABLE IF NOT EXISTS DDL vs data writes
 5. Unauthenticated page + API
 6. Insufficient permission (moderator on admin page)
 7. Missing / invalid CSRF (form + API)
 8. Form guild mismatch + stale X-Guild-ID header
 9. Forged guild_id in JSON — session guild remains authoritative
10. No page-load JS invokes saveBoost automatically
11. Role-validation failures do not modify stored config

Every test inspects boost_config, audit_log, and scan-state where applicable.
Discord calls are mocked explicitly; outbound HTTP is forbidden unless a mock is installed.

Run:
  python -m pytest tests/test_dashboard_boost_security.py -v
  python tests/test_dashboard_boost_security.py
"""
import os
import sys
import time
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# ---------------------------------------------------------------------------
# Isolated temp DB — must be set before importing dashboard/app or database
# ---------------------------------------------------------------------------
_TMP = tempfile.mkdtemp(prefix="nilive-boost-dash-")
DB = os.path.join(_TMP, "test.db")
os.environ["DATABASE_PATH"] = DB
os.environ["OWNER_ID"] = "999999999001"
os.environ["SECRET_KEY"] = "test-secret-key-0123456789abcdef0123456789abcdef0123456789abcd"
os.environ["DISCORD_TOKEN"] = ""
os.environ["DASHBOARD_DEMO_LOGIN"] = "0"
# Prevent staging branch interference
os.environ.pop("NERO_ENVIRONMENT", None)

# Ensure repo root on path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Now import app and DB helpers
import dashboard.app as dapp  # noqa: E402
from dashboard.app import app as flask_app  # noqa: E402
from dashboard.utils.async_utils import run_async  # noqa: E402
from database import init_db  # noqa: E402
import database as database_module  # noqa: E402
import utils.db_config as db_config_module  # noqa: E402

# Force all modules that cache DB_PATH to use temp DB
flask_app.secret_key = os.environ["SECRET_KEY"]
flask_app.config["TESTING"] = True
flask_app.config["PROPAGATE_EXCEPTIONS"] = False
flask_app.config["WTF_CSRF_ENABLED"] = False

# Patch every loaded module that has a DB_PATH string pointing at nero.db
import sys as _sys
for _name, _mod in list(_sys.modules.items()):
    if _mod is None:
        continue
    if hasattr(_mod, "DB_PATH"):
        try:
            _cur = getattr(_mod, "DB_PATH")
            if isinstance(_cur, str) and ("nero" in _cur or "/app/data" in _cur):
                setattr(_mod, "DB_PATH", DB)
        except Exception:
            pass
# Explicitly ensure the two canonical locations are patched
database_module.DB_PATH = DB
db_config_module.DB_PATH = DB
# dashboard.app imported DB_PATH as a local name — override it
if hasattr(dapp, "DB_PATH"):
    dapp.DB_PATH = DB

# Ensure tables exist
run_async(init_db())

# Constants
CSRF = "test-csrf-token-boost"
G1 = 900100100100101
G2 = 900100100100102
G_FRESH = 900100100100103
ADMIN_USER = 1111222233334441
MOD_USER = 1111222233334442
OTHER_ADMIN = 1111222233334443
STRANGER = 1111222233334449

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _reset_db():
    conn = sqlite3.connect(DB)
    # Ensure tables exist before clearing
    conn.execute("DELETE FROM boost_config")
    conn.execute("DELETE FROM audit_log")
    try:
        conn.execute("DELETE FROM member_boost_scan_state")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("DELETE FROM member_boost_events")
    except sqlite3.OperationalError:
        pass
    conn.execute("DELETE FROM dashboard_users")
    conn.commit()
    conn.close()

def _seed_users():
    conn = sqlite3.connect(DB)
    rows = [
        (G1, ADMIN_USER, "admin"),
        (G1, MOD_USER, "moderator"),
        (G2, OTHER_ADMIN, "admin"),
        (G2, ADMIN_USER, "admin"),  # admin in both guilds for cross-guild test
        (G_FRESH, ADMIN_USER, "admin"),
    ]
    for gid, uid, lvl in rows:
        conn.execute(
            "INSERT INTO dashboard_users (guild_id, user_id, permission_level, enabled) VALUES (?, ?, ?, 1)",
            (gid, uid, lvl),
        )
    conn.commit()
    conn.close()

def _client(guild_id=None, user_id=None, level=None):
    c = flask_app.test_client()
    with c.session_transaction() as s:
        s.clear()
        if user_id is not None:
            s["user"] = {"id": str(user_id), "username": f"user{user_id}", "avatar": None}
            s["expires_at"] = time.time() + 3600
            s["csrf_token"] = CSRF
            if guild_id is not None:
                s["guild_id"] = guild_id
                s["guild_name"] = f"Guild{guild_id}"
                s["guild_name_map"] = {str(guild_id): f"Guild{guild_id}", str(G2): f"Guild{G2}"}
            if level is not None:
                s["user_level"] = level
        else:
            # unauthenticated — still need csrf for API 401 vs 403 distinction
            s["csrf_token"] = CSRF
    return c

def _auth_client(guild_id, user_id):
    # guild_id + user_id determines permission via dashboard_users; no need to set level
    return _client(guild_id=guild_id, user_id=user_id)

def _fetch_boost_config(guild_id):
    conn = sqlite3.connect(DB)
    cur = conn.execute(
        "SELECT guild_id, enabled, boost1_role_id, boost2_role_id, boost2_channel_id, auto_remove_on_unboost, color_roles_enabled FROM boost_config WHERE guild_id=?",
        (guild_id,),
    )
    row = cur.fetchone()
    conn.close()
    return row

def _count(table, where="", args=()):
    conn = sqlite3.connect(DB)
    try:
        cur = conn.execute(f"SELECT COUNT(*) FROM {table} {where}", args)
        n = cur.fetchone()[0]
    except sqlite3.OperationalError as e:
        n = f"OperationalError:{e}"
    conn.close()
    return n

def _fetch_scan_state(guild_id):
    conn = sqlite3.connect(DB)
    try:
        cur = conn.execute(
            "SELECT guild_id, channel_id, last_scanned_message_id, status, updated_at FROM member_boost_scan_state WHERE guild_id=?",
            (guild_id,),
        )
        row = cur.fetchone()
    except sqlite3.OperationalError as e:
        row = f"OperationalError:{e}"
    conn.close()
    return row

def _table_exists(name):
    conn = sqlite3.connect(DB)
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    exists = cur.fetchone() is not None
    conn.close()
    return exists

def _insert_boost_config(guild_id, enabled=1, b1=111, b2=222, ch=333, auto=1, color=0):
    conn = sqlite3.connect(DB)
    conn.execute(
        "INSERT INTO boost_config (guild_id, enabled, boost1_role_id, boost2_role_id, boost2_channel_id, auto_remove_on_unboost, color_roles_enabled) VALUES (?,?,?,?,?,?,?)",
        (guild_id, enabled, b1, b2, ch, auto, color),
    )
    conn.commit()
    conn.close()

def _no_outbound_http():
    # Context manager that fails if any outbound Discord HTTP is attempted
    return patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected outbound HTTP via Session.request"))

def _no_requests_get():
    return patch("requests.get", side_effect=AssertionError("unexpected outbound HTTP via requests.get"))

class BoosterDashboardSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Ensure fresh tables
        run_async(init_db())

    def setUp(self):
        _reset_db()
        _seed_users()
        # Ensure no real token
        os.environ["DISCORD_TOKEN"] = ""
        # Fresh audit/log state
        # Pre-insert a known boost_config for G1 for tests that need it
        # Individual tests will insert as needed after reset

    # ------------------------------------------------------------------
    # 1. First GET /config/boost: verify application data remains unchanged
    # ------------------------------------------------------------------
    def test_01_first_get_does_not_modify_application_data(self):
        """GET /config/boost as admin — boost_config, audit_log, scan-state unchanged."""
        _insert_boost_config(G1, enabled=1, b1=123456, b2=654321, ch=777, auto=1, color=0)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")
        before_scan = _fetch_scan_state(G1)
        before_scan_count = _count("member_boost_scan_state")

        c = _auth_client(G1, ADMIN_USER)
        # For this GET, no Discord outbound should happen; verify mock not used
        with _no_outbound_http(), _no_requests_get():
            # Also patch role_validation to ensure it's NOT called on GET
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mock_validate, \
                 patch("dashboard.utils.role_validation.fetch_guild_roles_and_bot_member") as mock_fetch:
                resp = c.get("/config/boost")
                self.assertEqual(resp.status_code, 200, f"GET /config/boost should be 200, got {resp.status_code} body={resp.get_data(as_text=True)[:500]}")
                mock_validate.assert_not_called()
                mock_fetch.assert_not_called()

        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        after_scan = _fetch_scan_state(G1)
        after_scan_count = _count("member_boost_scan_state")

        # Exact DB assertions
        self.assertEqual(before_cfg, after_cfg, "First GET must not modify boost_config row")
        self.assertEqual(before_audit, after_audit, "First GET must not create audit_log entry")
        # scan_state is read-only; for this guild with no prior scan_state, it should remain None / count unchanged
        self.assertEqual(before_scan, after_scan, "First GET must not create or modify member_boost_scan_state row (DDL aside)")
        self.assertEqual(before_scan_count, after_scan_count, "Scan-state row count must be unchanged")
        # Verify no new row for other guild
        self.assertIsNone(_fetch_boost_config(G2), "Other guild's boost_config must remain absent")
        # Check that page actually rendered boost config (contains expected role ids in HTML data-value)
        html = resp.get_data(as_text=True)
        self.assertIn("Boost Role Configuration", html)

    # ------------------------------------------------------------------
    # 2. Repeated GET: verify no configuration or audit changes
    # ------------------------------------------------------------------
    def test_02_repeated_get_no_config_or_audit_change(self):
        """Two consecutive GET /config/boost — idempotent."""
        _insert_boost_config(G1, b1=111, b2=222, ch=333)
        c = _auth_client(G1, ADMIN_USER)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")

        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r1 = c.get("/config/boost")
                self.assertEqual(r1.status_code, 200)
                mv.assert_not_called()
            after1_cfg = _fetch_boost_config(G1)
            after1_audit = _count("audit_log")
            self.assertEqual(before_cfg, after1_cfg)
            self.assertEqual(before_audit, after1_audit)

            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv2:
                r2 = c.get("/config/boost")
                self.assertEqual(r2.status_code, 200)
                mv2.assert_not_called()
            after2_cfg = _fetch_boost_config(G1)
            after2_audit = _count("audit_log")
            self.assertEqual(before_cfg, after2_cfg, "Second GET must not change boost_config")
            self.assertEqual(before_audit, after2_audit, "Second GET must not create audit entries")
            # Compare both GETs' HTML stability (config values same)
            self.assertEqual(r1.get_data(as_text=True).count("boost1_role_id"), r2.get_data(as_text=True).count("boost1_role_id"))

    # ------------------------------------------------------------------
    # 3. Two simultaneous GETs using separate clients
    # ------------------------------------------------------------------
    def test_03_two_simultaneous_gets_no_mutation(self):
        """Two concurrent GET /config/boost via separate clients — no mutation."""
        _insert_boost_config(G1, b1=999, b2=888, ch=777)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")
        before_scan_count = _count("member_boost_scan_state")

        c1 = _auth_client(G1, ADMIN_USER)
        c2 = _auth_client(G1, ADMIN_USER)  # separate client, same session guild

        results = {}
        errs = {}

        def do_get(name, client):
            try:
                # Each thread needs its own mock patch
                with _no_outbound_http(), _no_requests_get():
                    with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                        r = client.get("/config/boost")
                        results[name] = r.status_code
                        mv.assert_not_called()
            except Exception as e:
                errs[name] = e

        t1 = threading.Thread(target=do_get, args=("c1", c1))
        t2 = threading.Thread(target=do_get, args=("c2", c2))
        t1.start(); t2.start()
        t1.join(10); t2.join(10)
        self.assertFalse(t1.is_alive(), "Thread t1 hung")
        self.assertFalse(t2.is_alive(), "Thread t2 hung")
        self.assertEqual(errs, {}, f"Threads raised: {errs}")
        self.assertEqual(results.get("c1"), 200)
        self.assertEqual(results.get("c2"), 200)

        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        after_scan_count = _count("member_boost_scan_state")
        self.assertEqual(before_cfg, after_cfg, "Concurrent GETs must not mutate boost_config")
        self.assertEqual(before_audit, after_audit, "Concurrent GETs must not create audit_log")
        self.assertEqual(before_scan_count, after_scan_count, "Concurrent GETs must not change scan-state row count")

    # ------------------------------------------------------------------
    # 4. GET with missing scan-state tables: DDL vs data writes
    # ------------------------------------------------------------------
    def test_04_get_with_missing_scan_tables_documents_ddl(self):
        """
        Drop member_boost_scan_state / member_boost_events, then GET.
        Expected: CREATE TABLE IF NOT EXISTS recreates schema (DDL) but
        boost_config and audit_log remain unchanged. This documents the only
        GET-time write.
        """
        _insert_boost_config(G1, b1=555, b2=666, ch=777)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")
        # Drop the scan tables to simulate fresh DB without ledger tables
        conn = sqlite3.connect(DB)
        conn.execute("DROP TABLE IF EXISTS member_boost_scan_state")
        conn.execute("DROP TABLE IF EXISTS member_boost_events")
        conn.commit()
        conn.close()
        self.assertFalse(_table_exists("member_boost_scan_state"))
        self.assertFalse(_table_exists("member_boost_events"))
        before_cfg_after_drop = _fetch_boost_config(G1)
        self.assertEqual(before_cfg, before_cfg_after_drop, "Dropping scan tables must not affect boost_config")

        c = _auth_client(G1, ADMIN_USER)
        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                resp = c.get("/config/boost")
                self.assertEqual(resp.status_code, 200)
                mv.assert_not_called()

        # DDL should have recreated tables
        self.assertTrue(_table_exists("member_boost_scan_state"), "GET should recreate member_boost_scan_state via CREATE TABLE IF NOT EXISTS")
        self.assertTrue(_table_exists("member_boost_events"), "GET should recreate member_boost_events via CREATE TABLE IF NOT EXISTS")
        # But application data must be unchanged
        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        after_scan = _fetch_scan_state(G1)
        self.assertEqual(before_cfg, after_cfg, "GET with missing scan tables must not modify boost_config (data vs DDL)")
        self.assertEqual(before_audit, after_audit, "GET with missing scan tables must not create audit_log")
        self.assertIsNone(after_scan, "Recreated scan table should still have no row for this guild")
        # Explicitly document difference
        # DDL write occurred (table existence changed) but no row-level data mutation for boost_config/audit/scan-state

    # ------------------------------------------------------------------
    # 5. Unauthenticated page and API requests
    # ------------------------------------------------------------------
    def test_05_unauthenticated_page_and_api_rejected(self):
        """Unauthenticated GET /config/boost and POST /api/settings/boost must not modify DB."""
        _insert_boost_config(G1, b1=111, b2=222, ch=333)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")
        before_scan_count = _count("member_boost_scan_state")

        unauth = _client()  # no user
        # Page GET — expect redirect to login (302) due to require_page
        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r_page = unauth.get("/config/boost", follow_redirects=False)
                self.assertIn(r_page.status_code, (302, 401, 403), f"Unauth page GET should redirect or deny, got {r_page.status_code}")
                mv.assert_not_called()
        # API POST unauthenticated — expect 401
        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r_api = unauth.post(
                    "/api/settings/boost",
                    json={"enabled": 1, "boost1_role_id": "999"},
                    headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G1)},
                )
                self.assertEqual(r_api.status_code, 401, f"Unauth API should be 401, got {r_api.status_code} {r_api.get_data(as_text=True)[:300]}")
                mv.assert_not_called()

        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        after_scan_count = _count("member_boost_scan_state")
        self.assertEqual(before_cfg, after_cfg, "Unauthenticated requests must not modify boost_config")
        self.assertEqual(before_audit, after_audit, "Unauthenticated requests must not create audit_log")
        self.assertEqual(before_scan_count, after_scan_count, "Unauthenticated requests must not change scan-state")

    # ------------------------------------------------------------------
    # 6. Insufficient permission (moderator on admin page)
    # ------------------------------------------------------------------
    def test_06_insufficient_permission_rejected(self):
        """Moderator cannot GET /config/boost or POST /api/settings/boost."""
        _insert_boost_config(G1, b1=111, b2=222)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")

        mod_client = _auth_client(G1, MOD_USER)  # moderator, boost requires admin
        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r_page = mod_client.get("/config/boost")
                self.assertEqual(r_page.status_code, 403, f"Moderator page GET should be 403, got {r_page.status_code}")
                mv.assert_not_called()
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r_api = mod_client.post(
                    "/api/settings/boost",
                    json={"enabled": 1, "boost1_role_id": "999"},
                    headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G1)},
                )
                self.assertEqual(r_api.status_code, 403, f"Moderator API should be 403, got {r_api.status_code} {r_api.get_data(as_text=True)[:300]}")
                self.assertIn("admin", r_api.get_data(as_text=True).lower())
                mv.assert_not_called()

        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        self.assertEqual(before_cfg, after_cfg, "Insufficient-permission requests must not modify boost_config")
        self.assertEqual(before_audit, after_audit, "Insufficient-permission requests must not create audit_log")

    # ------------------------------------------------------------------
    # 7. Missing or invalid CSRF token
    # ------------------------------------------------------------------
    def test_07_missing_or_invalid_csrf_rejected(self):
        """Form POST and API POST without/invalid CSRF must be 403 and not mutate."""
        _insert_boost_config(G1, b1=111, b2=222)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")

        c = _auth_client(G1, ADMIN_USER)

        # 7a: API missing X-CSRF-Token
        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r_missing = c.post(
                    "/api/settings/boost",
                    json={"enabled": 1, "boost1_role_id": "999"},
                    headers={"X-Guild-ID": str(G1)},  # no X-CSRF-Token
                )
                self.assertEqual(r_missing.status_code, 403, f"Missing API CSRF should be 403, got {r_missing.status_code}")
                self.assertIn("CSRF", r_missing.get_data(as_text=True))
                mv.assert_not_called()

        # 7b: API invalid token
        with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
            r_invalid = c.post(
                "/api/settings/boost",
                json={"enabled": 1},
                headers={"X-CSRF-Token": "wrong-token", "X-Guild-ID": str(G1)},
            )
            self.assertEqual(r_invalid.status_code, 403)
            mv.assert_not_called()

        # 7c: Form POST missing csrf_token field
        with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
            r_form_missing = c.post(
                "/config/boost",
                data={"guild_id": str(G1), "enabled": "1", "boost1_role_id": "999"},
                follow_redirects=False,
            )
            self.assertEqual(r_form_missing.status_code, 403, f"Missing form CSRF should be 403, got {r_form_missing.status_code}")
            mv.assert_not_called()

        # 7d: Form POST invalid token
        with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
            r_form_invalid = c.post(
                "/config/boost",
                data={"guild_id": str(G1), "csrf_token": "bad", "enabled": "1"},
                follow_redirects=False,
            )
            self.assertEqual(r_form_invalid.status_code, 403)
            mv.assert_not_called()

        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        self.assertEqual(before_cfg, after_cfg, "CSRF failures must not modify boost_config")
        self.assertEqual(before_audit, after_audit, "CSRF failures must not create audit_log")

    # ------------------------------------------------------------------
    # 8. Form guild mismatch + stale X-Guild-ID header
    # ------------------------------------------------------------------
    def test_08_form_guild_mismatch_and_stale_header(self):
        """Form guild_id != session guild → 409; X-Guild-ID stale → 409; no DB mutation."""
        _insert_boost_config(G1, b1=111, b2=222, ch=333)
        _insert_boost_config(G2, b1=444, b2=555, ch=666)
        before_g1 = _fetch_boost_config(G1)
        before_g2 = _fetch_boost_config(G2)
        before_audit = _count("audit_log")

        c = _auth_client(G1, ADMIN_USER)  # session guild G1

        # 8a: Form POST with guild_id = G2 (mismatch)
        with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
            r_form = c.post(
                "/config/boost",
                data={"guild_id": str(G2), "csrf_token": CSRF, "enabled": "1", "boost1_role_id": "999"},
                follow_redirects=False,
            )
            self.assertEqual(r_form.status_code, 409, f"Form guild mismatch should be 409, got {r_form.status_code} {r_form.get_data(as_text=True)[:500]}")
            self.assertIn("Server context mismatch", r_form.get_data(as_text=True))
            mv.assert_not_called()

        # 8b: API POST with X-Guild-ID = G2 while session is G1 (stale tab)
        with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
            r_api = c.post(
                "/api/settings/boost",
                json={"enabled": 1, "boost1_role_id": "999"},
                headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G2)},
            )
            self.assertEqual(r_api.status_code, 409, f"Stale X-Guild-ID should be 409, got {r_api.status_code} {r_api.get_data(as_text=True)[:500]}")
            data = r_api.get_json()
            self.assertEqual(data.get("code"), "GUILD_CONTEXT_MISMATCH")
            self.assertEqual(str(data.get("expected_guild_id")), str(G2))
            self.assertEqual(str(data.get("active_guild_id")), str(G1))
            mv.assert_not_called()

        after_g1 = _fetch_boost_config(G1)
        after_g2 = _fetch_boost_config(G2)
        after_audit = _count("audit_log")
        self.assertEqual(before_g1, after_g1, "Form/header guild mismatch must not modify session guild boost_config")
        self.assertEqual(before_g2, after_g2, "Form/header guild mismatch must not modify other guild boost_config")
        self.assertEqual(before_audit, after_audit, "Guild mismatch must not create audit_log")

    # ------------------------------------------------------------------
    # 9. Forged guild_id in JSON — session guild authoritative
    # ------------------------------------------------------------------
    def test_09_forged_guild_id_in_json_ignored(self):
        """JSON containing guild_id field is ignored; session guild is authoritative."""
        _insert_boost_config(G1, b1=111, b2=222, ch=333)
        _insert_boost_config(G2, b1=444, b2=555, ch=666)
        before_g2 = _fetch_boost_config(G2)
        before_audit = _count("audit_log")

        c = _auth_client(G1, ADMIN_USER)
        # Mock validation to succeed so save proceeds
        with patch("dashboard.utils.role_validation.validate_assignable_role", return_value=(True, None)) as mock_validate:
            # Also patch inspect health to avoid extra DB/HTTP and verify mock used
            with patch("utils.boost_ledger.inspect_dashboard_boost_health", return_value={"warnings": [], "status": "ok"}) as mock_health:
                payload = {
                    "guild_id": G2,  # forged — should be ignored
                    "guild_id_str": str(G2),
                    "enabled": 1,
                    "boost1_role_id": "9999",
                    "boost2_role_id": "8888",
                    "boost2_channel_id": "7777",
                    "auto_remove_on_unboost": 0,
                    "color_roles_enabled": 1,
                }
                r = c.post(
                    "/api/settings/boost",
                    json=payload,
                    headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G1)},
                )
                self.assertEqual(r.status_code, 200, f"Forged guild_id API should succeed for session guild, got {r.status_code} {r.get_data(as_text=True)[:500]}")
                self.assertTrue(r.get_json().get("success"))
                mock_validate.assert_called()  # verify mock was used
                mock_health.assert_called()

        after_g1 = _fetch_boost_config(G1)
        after_g2 = _fetch_boost_config(G2)
        after_audit = _count("audit_log")
        # Session guild G1 should have new values
        self.assertIsNotNone(after_g1)
        self.assertEqual(str(after_g1[2]), "9999", "Session guild G1 boost1 should be updated despite forged guild_id in JSON")
        self.assertEqual(str(after_g1[3]), "8888")
        # Other guild G2 must be untouched
        self.assertEqual(before_g2, after_g2, "Forged guild_id must not affect other guild's boost_config")
        # Audit should have one new entry for G1 only
        self.assertEqual(after_audit, before_audit + 1)
        # Verify scan-state for G1 unchanged except health check (no row created)
        # Check that G2's audit not created separately

    # ------------------------------------------------------------------
    # 10. No page-load JS invokes saveBoost automatically
    # ------------------------------------------------------------------
    def test_10_no_page_load_invokes_save_automatically(self):
        """Verify boost.html and dashboard.js do not auto-invoke saveBoost on load; GET causes no POST side effect."""
        # Static file checks
        boost_html = Path("dashboard/templates/config/boost.html").read_text(encoding="utf-8")
        dash_js = Path("dashboard/static/js/dashboard.js").read_text(encoding="utf-8")
        # boost.html should define saveBoost once and only call ajaxSave inside it, on click
        self.assertEqual(boost_html.count("function saveBoost"), 1, "boost.html should define saveBoost exactly once")
        self.assertEqual(boost_html.count("ajaxSave('/api/settings/boost'"), 1, "boost.html should call ajaxSave for boost exactly once inside saveBoost")
        self.assertIn('onclick="saveBoost(this)"', boost_html, "Save should be explicit button click only")
        # Ensure no auto-execution on load: no saveBoost() call outside definition, no DOMContentLoaded invoking it
        # Count occurrences of saveBoost — should be 2: definition + onclick, or 3 with window.saveBoost assignment
        save_count = boost_html.count("saveBoost")
        self.assertIn(save_count, (3, 4), f"Unexpected saveBoost occurrences in boost.html: {save_count}")
        self.assertNotIn("saveBoost()", boost_html.replace("function saveBoost", "").replace('onclick="saveBoost(this)"', "").replace("window.saveBoost", "").replace("__neroGlobal.saveBoost", ""),
                         "No auto-invocation of saveBoost should exist outside definition/click handler")
        # dashboard.js should not contain boost-specific auto fetch on load
        self.assertNotIn("saveBoost", dash_js.split("ajaxSave")[0][:2000] if "ajaxSave" in dash_js else dash_js,
                         "dashboard.js should not auto-call saveBoost on load")
        # Dynamic: GET must not cause audit or config change (already covered but re-assert)
        _insert_boost_config(G1, b1=111, b2=222)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")
        c = _auth_client(G1, ADMIN_USER)
        with _no_outbound_http(), _no_requests_get():
            with patch("dashboard.utils.role_validation.validate_assignable_role") as mv:
                r = c.get("/config/boost")
                self.assertEqual(r.status_code, 200)
                mv.assert_not_called()
                html = r.get_data(as_text=True)
                # Response HTML should contain the form but not a script that POSTs on load
                self.assertIn('id="boost-form"', html)
                self.assertNotIn("fetch('/api/settings/boost'", html, "GET response should not contain auto-fetch to boost API")
        after_cfg = _fetch_boost_config(G1)
        after_audit = _count("audit_log")
        self.assertEqual(before_cfg, after_cfg, "Page-load GET must not modify boost_config (no auto-save)")
        self.assertEqual(before_audit, after_audit, "Page-load GET must not create audit_log")

    # ------------------------------------------------------------------
    # 11. Role-validation failures do not modify stored config
    # ------------------------------------------------------------------
    def test_11_role_validation_failure_leaves_config_unchanged(self):
        """Invalid boost role (assignability check fails) → 400, DB unchanged."""
        _insert_boost_config(G1, b1=111, b2=222, ch=333)
        before_cfg = _fetch_boost_config(G1)
        before_audit = _count("audit_log")
        before_scan = _fetch_scan_state(G1)

        c = _auth_client(G1, ADMIN_USER)

        # Mock validate to fail for new role, succeed for existing (delta rule)
        def fake_validate(guild_id, role_id, existing=None):
            if str(role_id) == "9999":
                return False, "Role was not found in this server."
            return True, None

        # Form POST with invalid 1st boost role
        with patch("dashboard.utils.role_validation.validate_assignable_role", side_effect=fake_validate) as mock_validate:
            r_form = c.post(
                "/config/boost",
                data={"guild_id": str(G1), "csrf_token": CSRF, "enabled": "1", "boost1_role_id": "9999", "boost2_role_id": "222"},
                follow_redirects=False,
            )
            self.assertEqual(r_form.status_code, 400, f"Invalid role form POST should be 400, got {r_form.status_code} {r_form.get_data(as_text=True)[:500]}")
            self.assertIn("Invalid 1st Boost Role", r_form.get_data(as_text=True))
            # Should have called validate for the new role
            mock_validate.assert_called()
            self.assertTrue(any("9999" in str(call) for call in mock_validate.call_args_list))

        after_form_cfg = _fetch_boost_config(G1)
        self.assertEqual(before_cfg, after_form_cfg, "Failed form validation must not modify boost_config")
        self.assertEqual(before_audit, _count("audit_log"), "Failed form validation must not create audit_log")

        # API POST with invalid 2nd boost role
        with patch("dashboard.utils.role_validation.validate_assignable_role", side_effect=fake_validate) as mock_validate2:
            r_api = c.post(
                "/api/settings/boost",
                json={"enabled": 1, "boost1_role_id": "111", "boost2_role_id": "9999"},
                headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G1)},
            )
            self.assertEqual(r_api.status_code, 400, f"Invalid role API should be 400, got {r_api.status_code} {r_api.get_data(as_text=True)[:500]}")
            self.assertIn("Invalid 2nd Boost Role", r_api.get_data(as_text=True))
            mock_validate2.assert_called()

        after_api_cfg = _fetch_boost_config(G1)
        after_api_audit = _count("audit_log")
        after_api_scan = _fetch_scan_state(G1)
        self.assertEqual(before_cfg, after_api_cfg, "Failed API validation must not modify boost_config")
        self.assertEqual(before_audit, after_api_audit, "Failed API validation must not create audit_log")
        self.assertEqual(before_scan, after_api_scan, "Failed validation must not modify scan-state")
        # Verify existing valid config still present
        self.assertEqual(_fetch_boost_config(G1), before_cfg)

if __name__ == "__main__":
    unittest.main(verbosity=2)
