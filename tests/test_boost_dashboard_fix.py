"""
Regression test for Boost Dashboard access fix — GET must stay 200 even when
boost health diagnostics fail, and permission/CSRF/guild checks remain enforced.

Covers diagnostic requirements:
 - Authentication / session validity
 - LEVEL_ADMIN via require_page("boost") / user_can_access_page
 - Guild selection / active guild context
 - Redirects / 403 / 404
 - Resilience to utils.boost_ledger failures (the surgical fix)
"""
import os, sys, tempfile, time, sqlite3
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="boost-fix-")
DB = os.path.join(_TMP, "test.db")
os.environ["DATABASE_PATH"] = DB
os.environ["OWNER_ID"] = "999999999001"
os.environ["SECRET_KEY"] = "test-secret-key-0123456789abcdef0123456789abcdef0123456789abcd"
os.environ["DISCORD_TOKEN"] = ""
os.environ["DASHBOARD_DEMO_LOGIN"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dashboard.app as dapp
from dashboard.app import app
from dashboard.utils.async_utils import run_async
from database import init_db
import database, utils.db_config
for mod in [database, utils.db_config, dapp]:
    if hasattr(mod, "DB_PATH"):
        mod.DB_PATH = DB
import dashboard.permissions as dperm
import utils.boost_ledger as bledger
for mod in [dperm, bledger]:
    if hasattr(mod, "DB_PATH"):
        mod.DB_PATH = DB

app.config["TESTING"] = True
app.config["PROPAGATE_EXCEPTIONS"] = False
run_async(init_db())

G1=900100100100101
G2=900100100100102
ADMIN=1111222233334441
MOD=1111222233334442
CSRF="test-csrf-fix"

def reset():
    conn=sqlite3.connect(DB)
    conn.execute("DELETE FROM boost_config")
    conn.execute("DELETE FROM audit_log")
    try:
        conn.execute("DELETE FROM member_boost_scan_state")
    except: pass
    conn.execute("DELETE FROM dashboard_users")
    conn.commit(); conn.close()
    conn=sqlite3.connect(DB)
    conn.execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) VALUES (?,?,?,1)", (G1, ADMIN, "admin"))
    conn.execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) VALUES (?,?,?,1)", (G1, MOD, "moderator"))
    conn.execute("INSERT INTO dashboard_users (guild_id,user_id,permission_level,enabled) VALUES (?,?,?,1)", (G2, ADMIN, "admin"))
    conn.commit(); conn.close()

def client(guild, user, csrf=CSRF):
    c=app.test_client()
    with c.session_transaction() as s:
        s.clear()
        s["user"]={"id": str(user), "username": f"user{user}", "avatar": None}
        s["guild_id"]=guild
        s["guild_name"]=f"Guild{guild}"
        s["guild_name_map"]={str(guild): f"Guild{guild}"}
        s["expires_at"]=time.time()+3600
        s["csrf_token"]=csrf
    return c

import unittest

class BoostDashboardFixTests(unittest.TestCase):
    def setUp(self):
        reset()
        # ensure no real token
        os.environ["DISCORD_TOKEN"]=""
        conn=sqlite3.connect(DB)
        conn.execute("INSERT INTO boost_config (guild_id,enabled,boost1_role_id,boost2_role_id) VALUES (?,?,?,?)", (G1,1,111,222))
        conn.commit(); conn.close()

    def test_admin_can_open_boost(self):
        c=client(G1, ADMIN)
        r=c.get("/config/boost")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:500])
        self.assertIn("Boost Roles", r.get_data(as_text=True))

    def test_moderator_cannot_open_boost(self):
        c=client(G1, MOD)
        with c.session_transaction() as s:
            s.pop("user_level", None)
        r=c.get("/config/boost")
        self.assertEqual(r.status_code, 403)

    def test_admin_can_open_welcome_and_boost_same_session(self):
        c=client(G1, ADMIN)
        r1=c.get("/config/welcome")
        r2=c.get("/config/boost")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200, "Admin should be able to open both welcome and boost with same session/guild")

    def test_no_guild_redirects_to_server_select(self):
        c=app.test_client()
        with c.session_transaction() as s:
            s["user"]={"id": str(ADMIN), "username": "a", "avatar": None}
            s["expires_at"]=time.time()+3600
            s["csrf_token"]=CSRF
        r=c.get("/config/boost", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertIn("server", r.headers.get("Location",""))

    def test_unauth_redirects_to_login(self):
        c=app.test_client()
        with c.session_transaction() as s:
            s.clear()
            s["csrf_token"]=CSRF
        r=c.get("/config/boost", follow_redirects=False)
        self.assertIn(r.status_code, (302, 401, 403))

    def test_boost_stays_200_when_scan_state_raises(self):
        c=client(G1, ADMIN)
        with patch("utils.boost_ledger.get_scan_state", side_effect=RuntimeError("db down")):
            r=c.get("/config/boost")
            self.assertEqual(r.status_code, 200, "Boost GET must stay 200 even if get_scan_state raises (surgical fix)")
            html=r.get_data(as_text=True)
            self.assertIn("Boost Roles", html)
            # Failure must be visible, not silent
            self.assertIn("connectivity check to Discord is temporarily unavailable", html, "Health failure must show visible safe warning")

    def test_boost_stays_200_when_health_raises(self):
        c=client(G1, ADMIN)
        with patch("utils.boost_ledger.inspect_dashboard_boost_health", side_effect=RuntimeError("discord down")):
            r=c.get("/config/boost")
            self.assertEqual(r.status_code, 200, "Boost GET must stay 200 even if inspect_dashboard_boost_health raises")
            html=r.get_data(as_text=True)
            self.assertIn("Boost Roles", html)
            self.assertIn("connectivity check to Discord is temporarily unavailable", html)

    def test_api_save_succeeds_even_when_health_raises(self):
        c=client(G1, ADMIN)
        with patch("utils.boost_ledger.inspect_dashboard_boost_health", side_effect=RuntimeError("discord down")):
            r=c.post("/api/settings/boost", json={"enabled":1, "boost1_role_id":"111"}, headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G1)})
            self.assertEqual(r.status_code, 200)
            data=r.get_json()
            self.assertTrue(data.get("success"), "Save must succeed even if diagnostics fail")
            self.assertIn("connectivity check to Discord is temporarily unavailable", str(data.get("warnings", [])) + str(data.get("boost_health", {}).get("warnings", [])))

    def test_boost_link_visible_in_nav(self):
        html=open("dashboard/templates/base.html", encoding="utf-8").read()
        self.assertIn('href="/config/boost"', html)
        self.assertIn('hx-get="/config/boost"', html)
        # nav is inside {% if guild_id %} block, not permission-gated
        self.assertNotIn('{% if is_admin', html.split('href="/config/boost"')[0][-2000:])

    def test_csrf_and_guild_checks_preserved(self):
        c=client(G1, ADMIN)
        # wrong CSRF on POST
        r=c.post("/config/boost", data={"guild_id": str(G1), "csrf_token": "bad"}, follow_redirects=False)
        self.assertEqual(r.status_code, 403)
        # guild mismatch
        r2=c.post("/config/boost", data={"guild_id": str(G2), "csrf_token": CSRF}, follow_redirects=False)
        self.assertEqual(r2.status_code, 409)
        # API CSRF
        r3=c.post("/api/settings/boost", json={"enabled":1}, headers={"X-CSRF-Token": "bad", "X-Guild-ID": str(G1)})
        self.assertEqual(r3.status_code, 403)
        r4=c.post("/api/settings/boost", json={"enabled":1}, headers={"X-CSRF-Token": CSRF, "X-Guild-ID": str(G2)})
        self.assertEqual(r4.status_code, 409)

if __name__=="__main__":
    unittest.main(verbosity=2)
