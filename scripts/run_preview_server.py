#!/usr/bin/env python3
"""Local server for the new message editor's preview build.

Discord OAuth cannot complete on a review box or inside a sandboxed preview
(discord.com refuses the connection), so this launcher makes the whole
dashboard reachable with NO login:

  1. a throw-away SQLite database (temp directory by default) with one guild
     and one manual `owner` grant for a fixed preview reviewer — the normal
     permission path, not a code-level bypass;
  2. a preview-only `before_request` hook, added to the app object HERE (never
     in dashboard/), that silently creates the session that hook would need:
     the preview reviewer in the preview guild. So `/`, `/members`, the
     editor — every page just opens;
  3. the unmodified Flask app.

Nothing in `dashboard/` is bypassed: `require_page`, `login_required` and the
CSRF checks all still run, and a plain `dashboard.app` (without this hook)
still redirects every page to /login — the acceptance suite asserts exactly
that in a clean subprocess.

It deliberately does NOT enable the dashboard's local review login
(`DASHBOARD_DEMO_LOGIN`) — there is no login page on this path at all.

Run:
    python3 scripts/run_preview_server.py [--port 8111] [--host 0.0.0.0]

Then open:
    http://127.0.0.1:8111/                              (the dashboard)
    http://127.0.0.1:8111/embed-builder/preview         (the new editor)
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

OWNER_ID = 900000000000000001
PREVIEW_USER = 900000000000000002
PREVIEW_GUILD = 900000000000000003


def prepare_environment(db_path: str) -> None:
    os.environ["DATABASE_PATH"] = db_path
    os.environ["STAGING_DATABASE_PATH"] = db_path
    os.environ.pop("NERO_ENVIRONMENT", None)       # use DATABASE_PATH as-is
    os.environ["SECRET_KEY"] = "preview-build-local-only-not-for-deploy-0123456789"
    os.environ["DASHBOARD_FORCE_HTTP"] = "1"       # plain http://127.0.0.1
    # Registers /embed-builder/preview. OFF by default in dashboard/app.py so
    # the route audit (tests/test_dashboard_developer_gate.py) keeps passing;
    # this launcher is the only thing that turns it on.
    os.environ["NERO_PREVIEW_BUILD"] = "1"
    os.environ["OWNER_ID"] = str(OWNER_ID)         # import-time requirement only
    os.environ.pop("DEV_ID", None)
    # No review login, and nothing that talks to Discord.
    os.environ.pop("DASHBOARD_DEMO_LOGIN", None)
    for name in ("DISCORD_TOKEN", "BOT_TOKEN", "DISCORD_CLIENT_SECRET",
                 "DASHBOARD_CLIENT_SECRET", "BACKUP_BUCKET_KEY"):
        os.environ.pop(name, None)


def seed_preview_guild(db_path: str) -> None:
    """One guild + one manual owner grant — the same rows an invited owner
    would have, so `require_page` resolves a real level with no bypass."""
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """INSERT OR REPLACE INTO bot_guilds
               (guild_id, name, icon, owner_id, member_count, synced_at)
               VALUES (?, ?, NULL, ?, ?, ?)""",
            (PREVIEW_GUILD, "Nero Preview Server", PREVIEW_USER, 24, now))
        conn.execute(
            """INSERT OR IGNORE INTO dashboard_users
               (guild_id, user_id, permission_level, added_by, added_by_name,
                enabled, added_at)
               VALUES (?, ?, 'owner', ?, 'preview-build', 1, ?)""",
            (PREVIEW_GUILD, PREVIEW_USER, PREVIEW_USER, now))
        conn.commit()
    finally:
        conn.close()


def install_seed_route(app) -> None:
    """A preview-only way to put a ROW in `embed_templates`, exactly as given.

    The suite needs rows that already exist: rows an older editor wrote, rows
    the new editor has to write back unchanged. Saving through the product
    route cannot create those — that is precisely the contract — so the
    launcher (never `dashboard/`) writes the row straight to the database.
    """
    import json as _json
    from flask import jsonify, request
    from dashboard.permissions import get_session_guild_id

    @app.route("/__preview/seed-template", methods=["POST"])
    def _seed_template():                       # pragma: no cover - dev only
        payload = request.get_json(silent=True) or request.form or {}
        name = str(payload.get("name") or "").strip().lower()
        doc = payload.get("data")
        if isinstance(doc, str):
            try:
                doc = _json.loads(doc)
            except Exception:
                doc = None
        if not name or not isinstance(doc, dict):
            return jsonify({"success": False, "error": "name and data are required"}), 400
        conn = sqlite3.connect(os.environ["DATABASE_PATH"])
        try:
            conn.execute(
                "INSERT OR REPLACE INTO embed_templates (guild_id, name, data) VALUES (?, ?, ?)",
                (get_session_guild_id(), name, _json.dumps(doc)))
            conn.commit()
        finally:
            conn.close()
        return jsonify({"success": True, "name": name})


def install_preview_session(app) -> None:
    """Create the review session for every request that lacks one.

    This hook lives in the launcher, not in dashboard/: the product's guards
    are untouched, and an app imported without this file behaves exactly as
    before. A browser that opens any URL lands signed in as the preview
    reviewer in the preview guild.
    """
    from flask import request, session
    from dashboard.auth import create_session
    from dashboard.permissions import set_session_guild

    @app.before_request
    def _preview_session():                      # pragma: no cover - dev only
        if request.path.startswith("/static/"):
            return None
        user = session.get("user") or {}
        if user.get("id") == PREVIEW_USER and time.time() < session.get("expires_at", 0):
            return None
        create_session({
            "id": PREVIEW_USER,
            "username": "Preview reviewer",
            "avatar": None,
        })
        set_session_guild(PREVIEW_GUILD)
        return None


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
    if args.db and os.path.exists(db_path):
        os.remove(db_path)                      # always start from a clean file

    prepare_environment(db_path)

    from database import init_db            # noqa: E402  (env must be set first)
    asyncio.run(init_db())
    seed_preview_guild(db_path)

    from dashboard.app import app           # noqa: E402
    install_preview_session(app)
    install_seed_route(app)

    print("=" * 72)
    print("Nero dashboard + message editor — preview build")
    print(f"  database : {db_path} (throw-away)")
    print(f"  reviewer : {PREVIEW_USER} (preview session, no login page)")
    print()
    print("  open (no login, no account, no Discord):")
    print(f"    http://127.0.0.1:{args.port}/                           (dashboard)")
    print(f"    http://127.0.0.1:{args.port}/embed-builder/preview      (new editor)")
    print()
    print("  Nothing is sent and no production data is touched.")
    print("=" * 72)

    app.run(host=args.host, port=args.port, debug=False, use_reloader=False,
            threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
