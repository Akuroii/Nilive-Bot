"""Off-volume (Railway Bucket) backup: upload verification, failure handling,
retention, duplicate runs, credentials handling and restore validation.

The S3 side is a real HTTP S3 server (moto's ThreadedMotoServer) on 127.0.0.1,
so the real boto3/botocore stack, checksums and endpoint handling are exercised.
No Railway account, bucket or production data is touched.

Run:  python scripts/test_backup_remote.py      (needs requirements-dev.txt)
"""
import asyncio
import contextlib
import gzip
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-backup-remote-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "source.db")
os.environ["OWNER_ID"] = "999"
os.environ["SECRET_KEY"] = "test-only-secret-key-not-a-production-credential"
for _k in [k for k in os.environ if k.startswith("BACKUP_S3_")]:
    del os.environ[_k]

import aiosqlite  # noqa: E402
import boto3  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402

import database  # noqa: E402
import cogs.backup as backup_mod  # noqa: E402
from utils import backup_remote as br  # noqa: E402
from utils.backup_restore import verify_sqlite_database  # noqa: E402

SECRET = "TEST-SECRET-must-never-appear-anywhere-9f3a"
ACCESS = "TESTACCESSKEYID123"
_server = None
_endpoint = None


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def setUpModule():
    global _server, _endpoint
    port = _free_port()
    _server = ThreadedMotoServer(ip_address="127.0.0.1", port=port, verbose=False)
    _server.start()
    _endpoint = f"http://127.0.0.1:{port}"
    asyncio.run(database.init_db())


def tearDownModule():
    _server.stop()
    _TMP.cleanup()


def _admin_client():
    return boto3.client("s3", endpoint_url=_endpoint, region_name="us-east-1",
                        aws_access_key_id=ACCESS, aws_secret_access_key=SECRET)


def _env(bucket, **over):
    env = {"BACKUP_S3_ENDPOINT": _endpoint, "BACKUP_S3_BUCKET": bucket,
           "BACKUP_S3_ACCESS_KEY_ID": ACCESS, "BACKUP_S3_SECRET_ACCESS_KEY": SECRET,
           "BACKUP_S3_REGION": "auto"}
    env.update(over)
    return env


def _make_db(path, rows=("alpha", "βeta-✓")):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS probe(value TEXT)")
        db.executemany("INSERT INTO probe VALUES (?)", [(r,) for r in rows])


class ConfigTests(unittest.TestCase):
    def test_unset_means_not_configured(self):
        self.assertIsNone(br.load_config({}))

    def test_partial_config_fails_closed_without_leaking_values(self):
        with self.assertRaises(br.RemoteConfigError) as ctx:
            br.load_config({"BACKUP_S3_ENDPOINT": "https://t3.storageapi.dev",
                            "BACKUP_S3_BUCKET": "b", "BACKUP_S3_ACCESS_KEY_ID": ACCESS})
        msg = str(ctx.exception)
        self.assertIn("BACKUP_S3_SECRET_ACCESS_KEY", msg)
        self.assertNotIn(ACCESS, msg)

    def test_invalid_values_rejected(self):
        base = _env("b", BACKUP_S3_ENDPOINT="https://t3.storageapi.dev")
        for bad in ({"BACKUP_S3_ENDPOINT": "http://example.com"},
                    {"BACKUP_S3_ENDPOINT": "ftp://x"},
                    {"BACKUP_S3_PREFIX": "a/../b"},
                    {"BACKUP_S3_ADDRESSING": "weird"}):
            with self.subTest(bad=bad), self.assertRaises(br.RemoteConfigError):
                br.load_config({**base, **bad})

    def test_repr_hides_credentials(self):
        cfg = br.load_config(_env("b", BACKUP_S3_ENDPOINT="https://t3.storageapi.dev"))
        text = repr(cfg) + str(cfg)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(ACCESS, text)


def _obj(days_old, now, n=0):
    ts = now - timedelta(days=days_old)
    name = f"nero_backup_{ts:%Y%m%d_%H%M%S}_{n:08x}.db"
    return br.RemoteObject(f"p/backups/{name}.gz", name, ts, 1)


class RetentionSelectionTests(unittest.TestCase):
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def test_never_deletes_when_at_or_below_min_keep(self):
        objs = [_obj(d, self.now) for d in (400, 500, 600, 700, 800, 900, 1000)]
        self.assertEqual(br.select_deletions(objs, self.now), [])

    def test_newest_min_keep_survive_even_when_ancient(self):
        objs = [_obj(700 + i, self.now) for i in range(10)]
        doomed = {o.key for o in br.select_deletions(objs, self.now)}
        newest7 = {o.key for o in sorted(objs, key=lambda o: o.taken_at, reverse=True)[:7]}
        self.assertEqual(len(doomed), 3)
        self.assertFalse(doomed & newest7)

    def test_tiers_daily_weekly_monthly(self):
        objs = [_obj(d, self.now, d) for d in range(0, 200)]
        policy = br.RetentionPolicy(max_deletes=10_000)
        doomed = {o.key for o in br.select_deletions(objs, self.now, policy)}
        kept = [o for o in objs if o.key not in doomed]
        ages = sorted((self.now - o.taken_at).days for o in kept)
        self.assertTrue(set(range(0, 15)) <= set(ages), "one backup per day for 14 days is kept")
        self.assertLess(len(kept), 45, "older history is thinned out")
        self.assertIn(0, ages)
        self.assertGreater(max(ages), 150, "monthly tier keeps long history")

    def _same_day(self, days_ago, count, tag):
        """`count` backups made on one UTC day, newest has the highest index."""
        base = (self.now - timedelta(days=days_ago)).replace(hour=1, minute=0, second=0)
        out = []
        for n in range(count):
            ts = base + timedelta(minutes=n)
            name = f"nero_backup_{ts:%Y%m%d_%H%M%S}_{tag:04x}{n:04x}.db"
            out.append(br.RemoteObject(f"p/backups/{name}.gz", name, ts, 1))
        return out

    def test_restart_spam_is_thinned_after_48h_but_newest_seven_survive(self):
        policy = br.RetentionPolicy(max_deletes=100)
        recent = [br.RemoteObject(f"p/backups/r{i}.gz", f"nero_backup_20261225_11{i:04d}_{i:08x}.db",
                                  self.now - timedelta(minutes=i), 1) for i in range(1, 6)]
        old = self._same_day(5, 8, 1)  # 8 backups on one day, five days ago
        doomed = {o.key for o in br.select_deletions(recent + old, self.now, policy)}
        self.assertTrue(all(o.key not in doomed for o in recent), "everything < 48h is kept")
        # newest 7 overall = 5 recent + the 2 newest of the old day; the other 6 go
        self.assertEqual({o.key for o in old if o.key in doomed}, {o.key for o in old[:6]})

    def test_many_same_day_backups_collapse_to_the_protected_newest(self):
        policy = br.RetentionPolicy(max_deletes=100)
        recent = [br.RemoteObject(f"p/backups/r{i}.gz", f"nero_backup_20261225_11{i:04d}_{i:08x}.db",
                                  self.now - timedelta(minutes=i), 1) for i in range(1, 4)]
        many = self._same_day(5, 20, 2)
        doomed = {o.key for o in br.select_deletions(recent + many, self.now, policy)}
        survivors = [o for o in many if o.key not in doomed]
        self.assertEqual(len(survivors), 4, "7 protected = 3 recent + 4 newest of that day; 16 thinned")
        self.assertEqual({o.key for o in survivors}, {o.key for o in many[-4:]})

    def test_delete_cap_removes_oldest_first(self):
        objs = [_obj(300 + i, self.now) for i in range(40)]
        doomed = br.select_deletions(objs, self.now, br.RetentionPolicy(max_deletes=5))
        self.assertEqual(len(doomed), 5)
        oldest5 = sorted(objs, key=lambda o: o.taken_at)[:5]
        self.assertEqual({o.key for o in doomed}, {o.key for o in oldest5})


class _BucketCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bucket = f"test-{uuid.uuid4().hex[:12]}"
        _admin_client().create_bucket(Bucket=self.bucket)
        self.cfg = br.load_config(_env(self.bucket))
        self.dir = tempfile.mkdtemp(dir=_TMP.name)
        self.backup_dir = os.path.join(self.dir, "backups")
        self.live_db = os.path.join(self.dir, "live.db")
        _make_db(self.live_db)
        async with aiosqlite.connect(self.live_db) as db:  # backup_log lives in the live DB
            await db.execute("""CREATE TABLE backup_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL, size_bytes INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            await db.commit()
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(backup_mod, "DB_PATH", self.live_db))
        self.stack.enter_context(patch.object(backup_mod, "BACKUP_DIR", self.backup_dir))
        self.stack.enter_context(patch.object(backup_mod, "SECONDARY_BACKUP_DIR", None))
        self.stack.enter_context(patch.dict(os.environ, _env(self.bucket)))
        self.addCleanup(self.stack.close)
        self.counter = 0

    def remote_names(self):
        resp = _admin_client().list_objects_v2(Bucket=self.bucket)
        return sorted(o["Key"] for o in resp.get("Contents", []))

    def local_files(self):
        return sorted(f for f in os.listdir(self.backup_dir) if f.endswith(".db")) \
            if os.path.isdir(self.backup_dir) else []

    async def run_backup(self):
        """Run _do_backup and give it a distinct, ordered created_at (1-second default
        resolution would otherwise make 'newest' ambiguous)."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = await backup_mod._do_backup()
        self.counter += 1
        stamp = (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=self.counter))
        async with aiosqlite.connect(self.live_db) as db:
            await db.execute("UPDATE backup_log SET created_at=? WHERE filename=?",
                             (stamp.strftime("%Y-%m-%d %H:%M:%S"), result["filename"]))
            await db.commit()
        self.log = buf.getvalue()
        return result


class UploadAndRestoreTests(_BucketCase):
    async def test_upload_is_verified_and_restores_identically(self):
        result = await self.run_backup()
        self.assertTrue(result["remote_ok"])
        key = f"{self.cfg.backups_prefix}{result['filename']}.gz"
        self.assertEqual(self.remote_names(), [key])
        meta = _admin_client().head_object(Bucket=self.bucket, Key=key)["Metadata"]
        self.assertEqual(meta["integrity"], "ok")

        out = os.path.join(self.dir, "restored", "nero.db")
        res = await asyncio.to_thread(br.download_backup, self.cfg, key, out)
        self.assertTrue((await verify_sqlite_database(out))["ok"])
        self.assertEqual(res["sha256"], meta["src-sha256"])
        with sqlite3.connect(out) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT value FROM probe ORDER BY rowid")],
                             ["alpha", "βeta-✓"])
        self.assertEqual(Path(out).read_bytes(),
                         Path(self.backup_dir, result["filename"]).read_bytes())
        self.assertEqual(os.listdir(os.path.dirname(out)), ["nero.db"], "no temp files left behind")

    async def test_cli_restore_test_against_bucket(self):
        result = await self.run_backup()
        env = {**os.environ, **_env(self.bucket), "DATABASE_PATH": os.path.join(self.dir, "x.db"),
               "OWNER_ID": "1", "SECRET_KEY": "k" * 40}
        script = str(Path(__file__).resolve().parent / "backup_bucket.py")
        proc = subprocess.run(
            [sys.executable, script, "restore-test", "--latest", "--json",
             "--compare", os.path.join(self.backup_dir, result["filename"])],
            env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["integrity_check"], "ok")
        self.assertTrue(report["compare"]["identical_row_counts"])
        self.assertNotIn(SECRET, proc.stdout + proc.stderr)

    async def test_tampered_remote_object_is_rejected_and_leaves_no_file(self):
        result = await self.run_backup()
        key = f"{self.cfg.backups_prefix}{result['filename']}.gz"
        head = _admin_client().head_object(Bucket=self.bucket, Key=key)
        evil = gzip.compress(b"SQLite format 3\x00" + b"\x00" * 200)
        _admin_client().put_object(Bucket=self.bucket, Key=key, Body=evil, Metadata=head["Metadata"])
        out = os.path.join(self.dir, "tamper", "nero.db")
        with self.assertRaises(br.RemoteBackupError):
            await asyncio.to_thread(br.download_backup, self.cfg, key, out)
        self.assertEqual(os.listdir(os.path.dirname(out)), [])

    async def test_truncated_gzip_is_rejected(self):
        result = await self.run_backup()
        key = f"{self.cfg.backups_prefix}{result['filename']}.gz"
        head = _admin_client().head_object(Bucket=self.bucket, Key=key)
        body = _admin_client().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        _admin_client().put_object(Bucket=self.bucket, Key=key, Body=body[: len(body) // 2],
                                   Metadata=head["Metadata"])
        out = os.path.join(self.dir, "trunc", "nero.db")
        with self.assertRaises(br.RemoteBackupError):
            await asyncio.to_thread(br.download_backup, self.cfg, key, out)
        self.assertEqual(os.listdir(os.path.dirname(out)), [])

    async def test_download_refuses_to_overwrite_without_force(self):
        result = await self.run_backup()
        key = f"{self.cfg.backups_prefix}{result['filename']}.gz"
        out = os.path.join(self.dir, "existing.db")
        Path(out).write_bytes(b"keep me")
        with self.assertRaises(br.RemoteBackupError):
            await asyncio.to_thread(br.download_backup, self.cfg, key, out)
        self.assertEqual(Path(out).read_bytes(), b"keep me")


class DuplicateRunTests(_BucketCase):
    async def test_same_backup_uploaded_twice_is_idempotent(self):
        result = await self.run_backup()
        path = os.path.join(self.backup_dir, result["filename"])
        again = await br.aupload_backup(self.cfg, path)
        self.assertEqual(again["status"], "exists")
        self.assertEqual(len(self.remote_names()), 1)

    async def test_existing_key_with_different_content_is_never_overwritten(self):
        result = await self.run_backup()
        path = os.path.join(self.backup_dir, result["filename"])
        key = f"{self.cfg.backups_prefix}{result['filename']}.gz"
        before = _admin_client().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        _make_db(path, rows=("changed",))
        with self.assertRaises(br.RemoteBackupError):
            await br.aupload_backup(self.cfg, path)
        after = _admin_client().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        self.assertEqual(before, after)

    async def test_overlapping_runs_one_wins_other_is_refused(self):
        outcomes = await asyncio.gather(backup_mod._do_backup(), backup_mod._do_backup(),
                                        return_exceptions=True)
        ok = [o for o in outcomes if isinstance(o, dict)]
        refused = [o for o in outcomes if isinstance(o, backup_mod.BackupInProgress)]
        self.assertEqual((len(ok), len(refused)), (1, 1), outcomes)
        self.assertEqual(len(self.local_files()), 1)
        self.assertEqual(len(self.remote_names()), 1)
        again = await self.run_backup()  # lock was released
        self.assertTrue(again["remote_ok"])


class FailureHandlingTests(_BucketCase):
    async def test_unreachable_endpoint_keeps_local_backup_and_reports_failure(self):
        dead = f"http://127.0.0.1:{_free_port()}"
        with patch.dict(os.environ, {"BACKUP_S3_ENDPOINT": dead}):
            result = await self.run_backup()
        self.assertIs(result["remote_ok"], False)
        self.assertTrue(result["verified"])
        self.assertEqual(len(self.local_files()), 1)
        self.assertNotIn(SECRET, self.log)
        self.assertNotIn(ACCESS, self.log)
        self.assertIn("FAILED", self.log)

    async def test_missing_bucket_reports_failure(self):
        with patch.dict(os.environ, {"BACKUP_S3_BUCKET": "does-not-exist-bucket"}):
            result = await self.run_backup()
        self.assertIs(result["remote_ok"], False)
        self.assertEqual(len(self.local_files()), 1)
        self.assertNotIn(SECRET, json.dumps(result, default=str))

    async def test_local_backups_never_pruned_while_upload_fails_then_heal(self):
        dead = f"http://127.0.0.1:{_free_port()}"
        with patch.dict(os.environ, {"BACKUP_S3_ENDPOINT": dead}):
            for _ in range(9):
                self.assertIs((await self.run_backup())["remote_ok"], False)
        self.assertEqual(len(self.local_files()), 9, "nothing pruned although 9 > KEEP_BACKUPS")
        # bucket comes back: the next run uploads the backlog, then pruning may trim to 7
        result = await self.run_backup()
        self.assertTrue(result["remote_ok"])
        self.assertEqual(len(self.local_files()), 7)
        self.assertEqual(len(self.remote_names()), 10, "all 9 older + the new one are in the bucket")
        for name in self.local_files():  # every surviving local file also exists remotely
            self.assertIn(f"{self.cfg.backups_prefix}{name}.gz", self.remote_names())

    async def test_partial_config_fails_closed_and_protects_local_files(self):
        with patch.dict(os.environ, {"BACKUP_S3_SECRET_ACCESS_KEY": ""}):
            for _ in range(9):
                result = await self.run_backup()
        self.assertIs(result["remote_ok"], False)
        self.assertEqual(len(self.local_files()), 9)
        self.assertEqual(self.remote_names(), [])
        self.assertNotIn(SECRET, self.log)

    async def test_corrupt_local_backup_is_never_uploaded(self):
        real = backup_mod.verify_sqlite_database

        async def bad(_path):
            return {"ok": False, "results": ["*** in database main ***"]}
        with patch.object(backup_mod, "verify_sqlite_database", bad):
            with self.assertRaises(RuntimeError):
                await backup_mod._do_backup()
        self.assertEqual(self.remote_names(), [])
        self.assertEqual(self.local_files(), [])
        self.assertIs(backup_mod.verify_sqlite_database, real)

    async def test_low_disk_refuses_new_backup_and_touches_nothing(self):
        first = await self.run_backup()
        usage = type("U", (), {"total": 10, "used": 10, "free": 1})()
        with patch.object(backup_mod.shutil, "disk_usage", return_value=usage):
            with self.assertRaises(backup_mod.BackupSkipped):
                await backup_mod._do_backup()
        self.assertEqual(self.local_files(), [first["filename"]])
        self.assertEqual(len(self.remote_names()), 1)


class PruneEdgeTests(_BucketCase):
    async def test_row_for_missing_file_is_still_cleaned_up_when_remote_configured(self):
        async with aiosqlite.connect(self.live_db) as db:
            await db.execute("INSERT INTO backup_log (filename, size_bytes, created_at) VALUES "
                             "('nero_backup_20200101_000000_deadbeef.db', 1, '2020-01-01 00:00:00')")
            await db.commit()
        for _ in range(8):
            await self.run_backup()
        async with aiosqlite.connect(self.live_db) as db:
            rows = await (await db.execute("SELECT filename FROM backup_log")).fetchall()
        self.assertNotIn("nero_backup_20200101_000000_deadbeef.db", [r[0] for r in rows])
        self.assertEqual(len(rows), 7)


class InterruptedUploadTests(_BucketCase):
    async def test_upload_dying_midway_leaves_no_remote_object_and_keeps_local(self):
        real_client = br._client

        def flaky_client(cfg):
            client = real_client(cfg)

            def put(**kw):
                kw["Body"].read(1024)  # start streaming, then die
                raise ConnectionResetError("connection reset by peer")
            client.put_object = put
            return client
        with patch.object(br, "_client", flaky_client):
            result = await self.run_backup()
        self.assertIs(result["remote_ok"], False)
        self.assertEqual(self.remote_names(), [], "no partial object is visible")
        self.assertEqual(len(self.local_files()), 1)
        again = await self.run_backup()  # recovers: uploads the first one too
        self.assertTrue(again["remote_ok"])
        self.assertEqual(len(self.remote_names()), 2)


class CliTests(_BucketCase):
    def cli(self, *args, env=None):
        e = {**os.environ, **_env(self.bucket), "DATABASE_PATH": self.live_db,
             "OWNER_ID": "1", "SECRET_KEY": "k" * 40, **(env or {})}
        p = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "backup_bucket.py"), *args],
                           env=e, capture_output=True, text=True, timeout=120)
        self.assertNotIn(SECRET, p.stdout + p.stderr)
        return p.returncode, p.stdout + p.stderr

    async def test_upload_existing_dry_run_apply_and_repeat_without_duplicates(self):
        env_off = {k: v for k, v in os.environ.items() if not k.startswith("BACKUP_S3_")}
        with patch.dict(os.environ, env_off, clear=True):
            local = await backup_mod._do_backup()  # created with the bucket unconfigured
        path = os.path.join(self.backup_dir, local["filename"])
        rc, out = self.cli("upload-existing", self.backup_dir)
        self.assertEqual(rc, 0)
        self.assertIn("DRY", out)
        self.assertEqual(self.remote_names(), [])
        rc, out = self.cli("upload-existing", self.backup_dir, "--apply")
        self.assertEqual((rc, len(self.remote_names())), (0, 1), out)
        rc, out = self.cli("upload-existing", self.backup_dir, "--apply")
        self.assertIn("EXISTS", out)
        self.assertEqual(len(self.remote_names()), 1, "no duplicate")
        self.assertTrue(os.path.exists(path), "local file untouched")

    async def test_historical_snapshot_goes_outside_retention_prefix_and_survives(self):
        hist = os.path.join(self.dir, "pre_migration.db")
        _make_db(hist)
        rc, out = self.cli("upload-existing", hist, "--historical", "--apply")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.remote_names(), [f"{self.cfg.historical_prefix}pre_migration.db.gz"])
        rc, out = self.cli("upload-existing", hist, "--apply")  # not a managed name, no --historical
        self.assertNotEqual(rc, 0)
        for _ in range(9):
            await self.run_backup()
        self.assertIn(f"{self.cfg.historical_prefix}pre_migration.db.gz", self.remote_names())

    async def test_corrupt_file_is_not_uploaded(self):
        bad = os.path.join(self.dir, "nero_backup_20260101_000000_deadbeef.db")
        Path(bad).write_bytes(b"not a database" * 100)
        rc, out = self.cli("upload-existing", bad, "--apply")
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.remote_names(), [])

    async def test_download_refuses_live_database_path(self):
        result = await self.run_backup()
        key = f"{self.cfg.backups_prefix}{result['filename']}.gz"
        before = Path(self.live_db).read_bytes()
        rc, out = self.cli("download", "--key", key, "--out", self.live_db, "--force",
                           env={"DATABASE_PATH": self.live_db})
        self.assertNotEqual(rc, 0)
        self.assertIn("live database", out)
        self.assertEqual(Path(self.live_db).read_bytes(), before)

    async def test_missing_and_partial_credentials_fail_safely(self):
        env_off = {k: v for k, v in os.environ.items() if not k.startswith("BACKUP_S3_")}
        for env in (env_off, {**env_off, "BACKUP_S3_ENDPOINT": _endpoint, "BACKUP_S3_BUCKET": self.bucket}):
            p = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "backup_bucket.py"), "list"],
                               env=env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("FATAL", p.stderr + p.stdout)
            self.assertNotIn(SECRET, p.stdout + p.stderr)


class RestartInflationTests(_BucketCase):
    async def _scheduled_run(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            await backup_mod.Backup.daily_backup.coro(object.__new__(backup_mod.Backup))
        return buf.getvalue()

    async def test_repeated_restarts_do_not_create_more_backups_or_remote_objects(self):
        first = await self._scheduled_run()
        self.assertIn("Created", first)
        for _ in range(5):  # five restarts within minutes
            self.assertIn("skipped", await self._scheduled_run())
        self.assertEqual(len(self.local_files()), 1)
        self.assertEqual(len(self.remote_names()), 1)

    async def test_old_enough_backup_allows_scheduled_run_and_manual_is_never_throttled(self):
        await self.run_backup()  # created_at is set to 2026-01-01 by the helper -> old
        self.assertIn("Created", await self._scheduled_run())
        await backup_mod._do_backup()  # manual path ignores the interval
        self.assertEqual(len(self.remote_names()), 3)


class NotConfiguredTests(_BucketCase):
    async def test_unconfigured_behaviour_is_unchanged(self):
        with patch.dict(os.environ, {}, clear=False):
            for k in list(os.environ):
                if k.startswith("BACKUP_S3_"):
                    del os.environ[k]
            for _ in range(9):
                result = await self.run_backup()
        self.assertIsNone(result["remote_ok"])
        self.assertEqual(len(self.local_files()), 7, "classic KEEP_BACKUPS pruning still applies")
        self.assertEqual(self.remote_names(), [])


class RetentionExecutionTests(_BucketCase):
    def _seed(self, name, days_old, body=b"x"):
        ts = datetime.now(timezone.utc) - timedelta(days=days_old)
        key = f"{self.cfg.backups_prefix}nero_backup_{ts:%Y%m%d_%H%M%S}_{name:0>8}.db.gz"
        _admin_client().put_object(Bucket=self.bucket, Key=key, Body=body)
        return key

    async def test_retention_only_touches_managed_keys_and_keeps_newest(self):
        old = [self._seed(f"{i:08x}"[-8:], 500 + i) for i in range(10)]
        foreign = [f"{self.cfg.prefix}/historical/pre_migration.db.gz",
                   f"{self.cfg.backups_prefix}notes.txt",
                   f"{self.cfg.backups_prefix}sub/nero_backup_20200101_000000_deadbeef.db.gz",
                   f"{self.cfg.prefix}/other/nero_backup_20200101_000000_deadbeef.db.gz"]
        for k in foreign:
            _admin_client().put_object(Bucket=self.bucket, Key=k, Body=b"keep")
        result = await self.run_backup()  # uploads a fresh backup, then applies retention
        names = set(self.remote_names())
        for k in foreign:
            self.assertIn(k, names, f"foreign key deleted: {k}")
        survivors = [k for k in old if k in names]
        self.assertEqual(len(survivors), 6, "min_keep=7 counts the new backup; 6 of the old ones remain")
        self.assertIn(f"{self.cfg.backups_prefix}{result['filename']}.gz", names)
        self.assertEqual(len(result["remote"]["retention"]["deleted"]), 4)

    async def test_retention_refuses_when_fresh_upload_not_in_listing(self):
        self._seed("00000001", 400)
        with self.assertRaises(br.RemoteBackupError):
            await br.aapply_retention(self.cfg, required_key=f"{self.cfg.backups_prefix}missing.db.gz")
        self.assertEqual(len(self.remote_names()), 1)

    async def test_retention_failure_does_not_fail_the_backup(self):
        async def boom(*_a, **_k):
            raise br.RemoteBackupError("listing exploded")
        with patch.object(backup_mod.backup_remote, "aapply_retention", boom):
            result = await self.run_backup()
        self.assertTrue(result["remote_ok"])
        self.assertIn("listing exploded", result["remote"]["retention_error"])
        self.assertEqual(len(self.remote_names()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
