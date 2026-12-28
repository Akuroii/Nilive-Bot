#!/usr/bin/env python3
"""Local preview server for the new message editor (preview build).

WHY THIS EXISTS
---------------
The editor is a real dashboard page (`/embed-builder/preview`), behind the
normal session + `require_page("embedbuilder")` check — there is no separate
login page and no auth bypass in the product. Discord OAuth cannot complete
on a local/sandboxed box, so this launcher prepares everything a browser
session needs and nothing else:

  1. a THROW-AWAY SQLite database (temp directory by default) with one guild
     and one manual `owner` grant for the demo reviewer;
  2. the dashboard's own env-gated local review login (`DASHBOARD_DEMO_LOGIN=1`,
     a 404 unless this script sets it) — the same route
     scripts/preview_minigames_dashboard.py uses;
  3. the real Flask app, unmodified.

It never reads or writes production data: `DATABASE_PATH` points at the temp
file, and real credentials are removed from the child environment.

Run:
    python3 scripts/run_preview_server.py [--port 8111] [--host 0.0.0.0]

Then open (in this order):
    http://127.0.0.1:8111/demo-login              <- creates the review session
    http://127.0.0.1:8111/embed-builder/preview   <- the editor

The editor itself still sends nothing: drafts live in the browser's
IndexedDB, per (guild, format), and the preview pane is rendered from the
serialized payload.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

# Fixed demo identities: a reviewer who is NOT in OWNER_ID/DEV_ID, so the
# session is authorised by the guild grant seeded below (the same path a real
# invited admin takes), never by the developer bypass.
DEMO_USER = 900000000000000002
DEMO_GUILD = 900000000000000003
OWNER_ID = 900000000000000001


def prepare_environment(db_path: str) -> None:
    os.environ["DATABASE_PATH"] = db_path
    os.environ["STAGING_DATABASE_PATH"] = db_path
    os.environ.pop("NERO_ENVIRONMENT", None)       # use DATABASE_PATH as-is
    os.environ["SECRET_KEY"] = "preview-build-local-only-not-for-deploy-0123456789"
    os.environ["DASHBOARD_FORCE_HTTP"] = "1"       # plain http://127.0.0.1
    os.environ["OWNER_ID"] = str(OWNER_ID)
    os.environ.pop("DEV_ID", None)
    os.environ["DASHBOARD_DEMO_LOGIN"] = "1"
    os.environ["DASHBOARD_DEMO_USER_ID"] = str(DEMO_USER)
    os.environ["DASHBOARD_DEMO_USER_NAME"] = "Preview reviewer"
    os.environ["DASHBOARD_DEMO_GUILD_ID"] = str(DEMO_GUILD)
    # Nothing here talks to Discord; make sure an inherited shell cannot.
    for name in ("DISCORD_TOKEN", "BOT_TOKEN", "DISCORD_CLIENT_SECRET",
                 "DASHBOARD_CLIENT_SECRET", "BACKUP_BUCKET_KEY"):
        os.environ.pop(name, None)


def seed_guild(db_path: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """INSERT OR REPLACE INTO bot_guilds
               (guild_id, name, icon, owner_id, member_count, synced_at)
               VALUES (?, ?, NULL, ?, ?, ?)""",
            (DEMO_GUILD, "Nero Preview Server", DEMO_USER, 24, now))
        # A manual owner grant: get_user_permission_level() only trusts
        # "guild-owner-sync" rows against live Discord ownership, and this
        # row is deliberately not one of those.
        conn.execute(
            """INSERT OR IGNORE INTO dashboard_users
               (guild_id, user_id, permission_level, added_by, added_by_name,
                enabled, added_at)
               VALUES (?, ?, 'owner', ?, 'preview-build', 1, ?)""",
            (DEMO_GUILD, DEMO_USER, DEMO_USER, now))
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8111)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=None,
                        help="SQLite file to use (default: a temp directory)")
    args = parser.parse_args()

    db_path = args.db or os.path.join(
        tempfile.mkdtemp(prefix="nero_preview_"), "preview.db")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    if os.path.exists(db_path) and args.db:
        os.remove(db_path)                    # always start from a clean seed

    prepare_environment(db_path)

    from database import init_db            # noqa: E402  (env must be set first)
    asyncio.run(init_db())
    seed_guild(db_path)

    from dashboard.app import app           # noqa: E402

    print("=" * 72)
    print("Nero message editor — preview build")
    print(f"  database : {db_path}")
    print(f"  guild    : {DEMO_GUILD} (Nero Preview Server)")
    print(f"  reviewer : {DEMO_USER} (manual owner grant)")
    print()
    print("  1) create the local review session:")
    print(f"       http://127.0.0.1:{args.port}/demo-login")
    print("  2) open the editor:")
    print(f"       http://127.0.0.1:{args.port}/embed-builder/preview")
    print()
    print("  Nothing is sent and no production data is touched.")
    print("=" * 72)

    app.run(host=args.host, port=args.port, debug=False, use_reloader=False,
            threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
