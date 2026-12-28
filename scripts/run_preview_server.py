#!/usr/bin/env python3
"""Local server for the new message editor's preview build.

The page (`/embed-builder/preview`) is public on purpose: it is a review
artefact, it needs no session, no OAuth and no Discord account, and it reads no
database row, sends nothing and stores nothing. This launcher only gives the
Flask app the environment it refuses to boot without, against a throw-away
database, so the page can be opened on a review box or in a sandboxed preview.

What it does:
  1. points DATABASE_PATH at a temp SQLite file (never production data);
  2. supplies SECRET_KEY / OWNER_ID (required at import time) and removes real
     credentials from the environment;
  3. initialises the empty schema and starts the unmodified Flask app.

It deliberately does NOT enable the dashboard's local review login
(`DASHBOARD_DEMO_LOGIN`) — there is no login page on this path at all.

Run:
    python3 scripts/run_preview_server.py [--port 8111] [--host 0.0.0.0]

Then open:
    http://127.0.0.1:8111/embed-builder/preview
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
sys.path.insert(0, _ROOT)

OWNER_ID = 900000000000000001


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

    from dashboard.app import app           # noqa: E402

    print("=" * 72)
    print("Nero message editor — preview build")
    print(f"  database : {db_path} (throw-away)")
    print()
    print("  open the editor (no login, no account needed):")
    print(f"    http://127.0.0.1:{args.port}/embed-builder/preview")
    print()
    print("  Nothing is sent and no production data is touched.")
    print("=" * 72)

    app.run(host=args.host, port=args.port, debug=False, use_reloader=False,
            threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
