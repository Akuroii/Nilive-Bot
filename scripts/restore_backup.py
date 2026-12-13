#!/usr/bin/env python3
"""Restore an explicitly selected SQLite backup after stopping both services.

Example (paths are mandatory; there is no production default):
    python3 scripts/restore_backup.py \
        --backup /app/data/backups/nero_backup_....db \
        --dest /app/data/restored/nero.db \
        --confirm-stopped

Add --force only when replacing an existing destination. The source and the
restored temporary copy must both pass PRAGMA integrity_check before replacement.
"""
import argparse
import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils.backup_restore import restore_sqlite_database  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Verified, explicitly targeted SQLite restore")
    parser.add_argument("--backup", required=True, help="Backup file to restore FROM")
    parser.add_argument("--dest", required=True, help="Destination database path")
    parser.add_argument("--force", action="store_true", help="Replace an existing destination")
    parser.add_argument("--confirm-stopped", action="store_true",
                        help="Confirm the bot and Dashboard are stopped")
    args = parser.parse_args()
    if not args.confirm_stopped:
        parser.error("--confirm-stopped is required; never restore into a live database")
    try:
        result = asyncio.run(restore_sqlite_database(
            args.backup, args.dest, force=args.force, confirm_stopped=True))
    except Exception as exc:
        print(f"FATAL: restore failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
    print(f"Restore verified: {args.dest} ({', '.join(result['results'])})")
    print("Start the services only after reviewing the restored database.")


if __name__ == "__main__":
    main()
