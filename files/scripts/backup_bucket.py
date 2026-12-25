#!/usr/bin/env python3
"""Operator tool for the off-volume (Railway Bucket) SQLite backups.

Reads BACKUP_S3_* from the environment (never from arguments, never printed).
Nothing here writes to the live database or deletes anything.

  status                        config check + object count (no secrets shown)
  list                          managed backups, newest first
  upload-existing PATH...       dry run by default; --apply to upload local .db
                                files (each is integrity-checked first).
                                --historical puts them under <prefix>/historical/
                                where retention never looks.
  download --key K --out FILE   verified download (hashes + gunzip + PRAGMA
                                integrity_check) before FILE is written
  restore-test --latest|--key K download into a temp dir, integrity_check, list
                                table row counts; --compare FILE checks them
                                against a local database, --json for a report

Restoring INTO production is deliberately not here: download with this tool,
then use scripts/restore_backup.py with the services stopped.
"""
import argparse
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import backup_remote as br  # noqa: E402
from utils.backup_restore import verify_sqlite_database  # noqa: E402


def _config() -> br.RemoteConfig:
    try:
        cfg = br.load_config()
    except br.RemoteConfigError as exc:
        raise SystemExit(f"FATAL: {exc}")
    if cfg is None:
        raise SystemExit("FATAL: BACKUP_S3_* variables are not set")
    return cfg


def _table_counts(path: str) -> dict:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY 1")]
        return {t: db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


def cmd_status(_a):
    cfg = _config()
    objs, ignored = br.list_backups(cfg)
    print(f"configured: {cfg!r}")
    print(f"managed backups: {len(objs)} (unrecognised keys ignored: {ignored})")
    if objs:
        print(f"newest: {objs[0].name} ({objs[0].taken_at:%Y-%m-%d %H:%M:%S} UTC)")
        print(f"total stored: {sum(o.size for o in objs):,} bytes")


def cmd_list(_a):
    objs, _ = br.list_backups(_config())
    for o in objs:
        print(f"{o.taken_at:%Y-%m-%d %H:%M:%S}  {o.size:>12,}  {o.key}")
    if not objs:
        print("no managed backups")


def cmd_upload_existing(a):
    cfg = _config()
    files = []
    for p in a.paths:
        path = Path(p)
        files += sorted(path.glob("*.db")) if path.is_dir() else [path]
    if not files:
        raise SystemExit("no files given")
    failures = 0
    for f in files:
        if not f.is_file():
            print(f"SKIP  {f}: not a file")
            failures += 1
            continue
        check = asyncio.run(verify_sqlite_database(str(f)))
        if not check["ok"]:
            print(f"FAIL  {f.name}: integrity_check failed; not uploaded")
            failures += 1
            continue
        if a.historical:
            key = f"{cfg.historical_prefix}{f.name}.gz"
        elif br.BACKUP_NAME_RE.match(f.name):
            key = br.backup_key(cfg, f.name)
        else:
            print(f"SKIP  {f.name}: name is not a managed backup name; use --historical")
            failures += 1
            continue
        if not a.apply:
            print(f"DRY   {f.name} -> {key} (integrity ok)")
            continue
        try:
            res = br.upload_backup(cfg, str(f), key=key)
            print(f"{res['status'].upper():8} {f.name} -> {key} ({res['size_bytes']:,} bytes, verified)")
        except br.RemoteBackupError as exc:
            print(f"FAIL  {f.name}: {exc}")
            failures += 1
    if not a.apply:
        print("dry run only; re-run with --apply to upload")
    raise SystemExit(1 if failures else 0)


def _download_and_check(cfg, key, out, force):
    def check(path):
        result = asyncio.run(verify_sqlite_database(path))
        if not result["ok"]:
            raise br.RemoteBackupError(
                f"downloaded database failed integrity_check: {result['results']}")

    # Runs before the file is installed, so a bad download never replaces --out.
    return br.download_backup(cfg, key, out, force=force, validate=check)


def cmd_download(a):
    # Live-database protection FIRST (before config/network): the live DB
    # and its -wal/-shm/-journal sidecars are refused under every spelling
    # (relative, traversal, symlinks), and --force cannot bypass this.
    from utils.backup_restore import (
        ProtectedLiveDatabaseError,
        assert_destination_not_live_database,
    )
    try:
        assert_destination_not_live_database(a.out)
    except ProtectedLiveDatabaseError as exc:
        raise SystemExit(f"FATAL: {exc}")
    cfg = _config()
    res = _download_and_check(cfg, a.key, a.out, a.force)
    print(f"downloaded + verified: {res['path']} ({res['size_bytes']:,} bytes, sha256 {res['sha256']})")
    print("integrity_check: ok. To restore into production use scripts/restore_backup.py with services stopped.")


def cmd_restore_test(a):
    cfg = _config()
    key = a.key
    if a.latest:
        objs, _ = br.list_backups(cfg)
        if not objs:
            raise SystemExit("FATAL: no managed backups in the bucket")
        key = objs[0].key
    with tempfile.TemporaryDirectory(prefix="nilive-restore-test-") as tmp:
        res = _download_and_check(cfg, key, os.path.join(tmp, "restored.db"), False)
        counts = _table_counts(res["path"])
        report = {"key": key, "bytes": res["size_bytes"], "sha256": res["sha256"],
                  "integrity_check": "ok", "tables": len(counts), "rows": sum(counts.values())}
        if a.compare:
            other = _table_counts(a.compare)
            diff = {t: (other.get(t), counts.get(t)) for t in sorted(set(other) | set(counts))
                    if other.get(t) != counts.get(t)}
            report["compare"] = {"file": a.compare, "identical_row_counts": not diff, "differences": diff}
        print(json.dumps(report, indent=2) if a.json else
              "\n".join(f"{k}: {v}" for k, v in report.items()))
        if a.compare and report["compare"]["differences"]:
            raise SystemExit(1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    up = sub.add_parser("upload-existing")
    up.add_argument("paths", nargs="+")
    up.add_argument("--apply", action="store_true")
    up.add_argument("--historical", action="store_true")
    up.set_defaults(fn=cmd_upload_existing)
    dl = sub.add_parser("download")
    dl.add_argument("--key", required=True)
    dl.add_argument("--out", required=True)
    dl.add_argument("--force", action="store_true")
    dl.set_defaults(fn=cmd_download)
    rt = sub.add_parser("restore-test")
    g = rt.add_mutually_exclusive_group(required=True)
    g.add_argument("--latest", action="store_true")
    g.add_argument("--key")
    rt.add_argument("--compare")
    rt.add_argument("--json", action="store_true")
    rt.set_defaults(fn=cmd_restore_test)
    args = ap.parse_args()
    try:
        args.fn(args)
    except br.RemoteBackupError as exc:
        raise SystemExit(f"FATAL: {exc}")


if __name__ == "__main__":
    main()
