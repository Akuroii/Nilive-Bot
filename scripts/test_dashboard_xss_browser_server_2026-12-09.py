"""Local-only actual-page harness for the Chromium XSS regression.

Uses a temporary database and patched authentication/authorization. It never
connects to Discord or a production database. Run the companion .mjs probe.
"""
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-xss-pages-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "runtime.db")
os.environ["OWNER_ID"] = "999"
os.environ["SECRET_KEY"] = "test-only-not-a-credential-1234567890abcdef"
os.environ["DASHBOARD_FORCE_HTTP"] = "1"

import database
import dashboard.permissions as permissions
from dashboard.app import app
from utils.trade_engine import ensure_trade_table

GUILD = 10
MALICIOUS = '<img src=x onerror="window.pwned=(window.pwned||0)+1">'


async def prepare():
    await database.init_db()
    await ensure_trade_table()


asyncio.run(prepare())
permissions._get_permission_level = AsyncMock(return_value="owner")
import dashboard.auth as auth
auth.is_session_valid = lambda: True
auth.refresh_session_if_needed = lambda: None


@app.get("/__probe/login", endpoint="probe_login")
def login():
    from flask import session
    session.update(user={"id": "999", "username": "probe"}, guild_id=GUILD,
                   csrf_token="probe", logged_in=True)
    return "ok"


@app.get("/__probe/currency", endpoint="probe_currency")
def currency():
    from flask import request
    name = request.args.get("name", MALICIOUS)
    with sqlite3.connect(database.DB_PATH) as db:
        db.execute("INSERT OR REPLACE INTO guild_settings(guild_id,currency_name,diamond_name,coin_emoji_id,diamond_emoji_id) VALUES (?,?,?,?,?)",
                   (GUILD, name, name, "🌙", "💎"))
        db.execute("DELETE FROM trade_history WHERE guild_id=?", (GUILD,))
        db.execute("INSERT INTO trade_history(guild_id,user_a,user_b,offer_a,offer_b) VALUES (?,?,?,?,?)",
                   (GUILD, 100, 200, json.dumps({"coins": 5, "diamonds": 0, "items": {}}),
                    json.dumps({"coins": 0, "diamonds": 2, "items": {}})))
        db.execute("DELETE FROM leveling_currency_rewards WHERE guild_id=?", (GUILD,))
        db.execute("INSERT INTO leveling_currency_rewards(guild_id,level,currency,amount,audience) VALUES (?,1,'balance',5,'everyone')", (GUILD,))
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("NILIVE_PROBE_PORT", "8765")),
            debug=False, use_reloader=False)
