#!/usr/bin/env python3
"""Round-trip every `embed_templates` row through the new message editor.

Read-only by construction:
  * the database is copied to a temporary directory first, and the copy is
    opened with SQLite's `mode=ro` URI, so no write can reach any file;
  * the input file is only ever opened for reading (`shutil.copy2`), and its
    size and mtime are checked before and after to prove it;
  * nothing is written back to disk anywhere except the temporary files this
    script deletes on the way out.

Usage
    python3 scripts/audit_template_roundtrip.py --db /path/to/nero.db
    python3 scripts/audit_template_roundtrip.py --db copy.db --guild 123 --json

Exit code is 1 when any row would change, 0 when every row survives.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODE_HELPER = ROOT / "scripts" / "roundtrip_rows.js"
DEFAULT_DB = os.getenv("DATABASE_PATH", "/app/data/nero.db")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Check that every saved template survives the new editor's load → save round trip.",
    )
    parser.add_argument("--db", default=DEFAULT_DB,
                        help=f"database to inspect (default: {DEFAULT_DB}); it is never written to")
    parser.add_argument("--guild", default=None,
                        help="only check rows for this guild id")
    parser.add_argument("--name", default=None,
                        help="only check this template name (case-insensitive)")
    parser.add_argument("--limit", type=int, default=0,
                        help="stop after this many rows (0 = all)")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    return parser.parse_args(argv)


def read_rows(db_path: str, guild: str | None, name: str | None, limit: int):
    """Read rows from a throwaway copy, opened read-only."""
    source = Path(db_path)
    if not source.is_file():
        raise SystemExit(f"No database at {db_path}")

    before = (source.stat().st_size, source.stat().st_mtime_ns)

    with tempfile.TemporaryDirectory(prefix="nero-roundtrip-") as workdir:
        copy_path = Path(workdir) / "copy.db"
        shutil.copy2(source, copy_path)
        # Any `-wal` / `-shm` sidecar belongs to the copy too, so the snapshot
        # is complete and the original is never opened.
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(source) + suffix)
            if sidecar.is_file():
                shutil.copy2(sidecar, Path(str(copy_path) + suffix))

        conn = sqlite3.connect(f"file:{copy_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "embed_templates" not in tables:
                raise SystemExit("This database has no embed_templates table.")
            query = "SELECT guild_id, name, data FROM embed_templates"
            clauses, params = [], []
            if guild:
                clauses.append("guild_id = ?")
                params.append(int(guild))
            if name:
                clauses.append("lower(name) = ?")
                params.append(name.strip().lower())
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY guild_id, name"
            if limit:
                query += " LIMIT ?"
                params.append(int(limit))
            rows = [
                {"guild_id": str(row["guild_id"]), "name": row["name"], "data": row["data"]}
                for row in conn.execute(query, params)
            ]
        finally:
            conn.close()

    after = (source.stat().st_size, source.stat().st_mtime_ns)
    if before != after:
        raise SystemExit(
            "Refusing to continue: the input file changed while it was only meant to be read.")
    return rows


def run_helper(rows, as_json: bool):
    payload = json.dumps(rows)
    command = [os.getenv("NODE", "node"), str(NODE_HELPER)]
    if as_json:
        command.append("--json")
    try:
        result = subprocess.run(command, input=payload, text=True,
                                capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise SystemExit(f"node is required to run this check ({exc})")
    if result.stderr.strip():
        sys.stderr.write(result.stderr)
    return result.returncode, result.stdout


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    rows = read_rows(args.db, args.guild, args.name, args.limit)

    if not rows:
        print("No embed_templates rows matched.")
        return 0

    code, out = run_helper(rows, args.json)
    print(out.rstrip())
    if code not in (0, 1):
        return code

    if args.json:
        try:
            summary = json.loads(out)
        except ValueError:
            return 1
        return 0 if summary.get("failed", 1) == 0 else 1
    return 0 if " 0 would change" in out else 1


if __name__ == "__main__":
    sys.exit(main())
