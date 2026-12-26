"""Hardening regressions for the Railway Bucket backup implementation (bf90c68):

A. A local backup may only be pruned after the remote object's ACTUAL content
   is streamed back and its decompressed SHA-256 matches the local file.
   Corrupted bytes with intact metadata, missing/truncated objects and bad
   metadata must never authorize deletion (primary, secondary, or log row).
B. Restore/download destinations resolving to the live database or its
   -wal/-shm/-journal sidecars are refused under every spelling (direct,
   traversal, relative, symlinked dir/file) and even with force, before any
   network/file write; staging destinations still work.
C. BACKUP_MIN_FREE_MB parsing never crashes import (missing/empty/
   non-numeric/zero/negative fall back to the conservative default), valid
   positives are honored, and a low-disk refusal still runs safe (verified)
   pruning first while creating nothing.

S3 side is moto's ThreadedMotoServer on 127.0.0.1 (see requirements-dev.txt),
exactly like scripts/test_backup_remote.py. Temporary files only.
Run:  python3 scripts/test_backup_remote_hardening.py
"""
import asyncio
import contextlib
import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ROOT = Path(__file__).resolve().parents[1]
_TMP = tempfile.TemporaryDirectory(prefix="nilive-backup-hardening-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "source.db")
os.environ["OWNER_ID"] = "999"
os.environ["SECRET_KEY"] = "test-only-secret-key-not-a-production-credential"
for _k in [k for k in os.environ if k.startswith("BACKUP_S3_") or k == "BACKUP_MIN_FREE_MB"]:
    del os.environ[_k]

import aiosqlite  # noqa: E402
import boto3  # noqa: E402
from moto.server import ThreadedMotoServer  # noqa: E402

import cogs.backup as backup_mod  # noqa: E402
import utils.db_config as db_config  # noqa: E402
from utils import backup_remote as br  # noqa: E402
from utils import backup_restore as br_restore  # noqa: E402
from utils.backup_restore import (  # noqa: E402
    ProtectedLiveDatabaseError,
    assert_destination_not_live_database,
    restore_sqlite_database,
    verify_sqlite_database,
)

_spec = importlib.util.spec_from_file_location(
    "backup_bucket_cli", ROOT / "scripts" / "backup_bucket.py")
bucket_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bucket_cli)

ACCESS = "TESTACCESSKEYID123"
SECRET = "TEST-SECRET-must-never-appear-anywhere-9f3a"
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


def tearDownModule():
    _server.stop()
    _TMP.cleanup()


def _admin():
    return boto3.client("s3", endpoint_url=_endpoint, region_name="us-east-1",
                        aws_access_key_id=ACCESS, aws_secret_access_key=SECRET)


def _env(bucket, **over):
    env = {"BACKUP_S3_ENDPOINT": _endpoint, "BACKUP_S3_BUCKET": bucket,
           "BACKUP_S3_ACCESS_KEY_ID": ACCESS, "BACKUP_S3_SECRET_ACCESS_KEY": SECRET,
           "BACKUP_S3_REGION": "auto"}
    env.update(over)
    return env


def _make_db(path, value="probe-value"):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS probe(value TEXT)")
        db.execute("INSERT INTO probe VALUES (?)", (value,))
        db.commit()
    return Path(path)


def _flip(data: bytes) -> bytes:
    mutated = bytearray(data)
    mutated[len(mutated) // 2] ^= 0xFF
    return bytes(mutated)


class _BucketCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bucket = f"test-{uuid.uuid4().hex[:12]}"
        _admin().create_bucket(Bucket=self.bucket)
        self.cfg = br.load_config(_env(self.bucket))
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.backup_dir = self.dir / "backups"
        self.secondary_dir = self.dir / "secondary"
        self.backup_dir.mkdir(parents=True)
        self.secondary_dir.mkdir(parents=True)
        self.live_db = self.dir / "live.db"
        _make_db(self.live_db)
        async with aiosqlite.connect(self.live_db) as db:
            await db.execute("""CREATE TABLE backup_log (id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL, size_bytes INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
            await db.commit()
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(backup_mod, "DB_PATH", str(self.live_db)))
        self.stack.enter_context(patch.object(backup_mod, "BACKUP_DIR", str(self.backup_dir)))
        self.stack.enter_context(patch.dict(os.environ, _env(self.bucket)))
        self.addCleanup(self.stack.close)

    def _seed(self, count=8):
        """Seed `count` managed backup files + log rows (oldest first)."""
        names = []
        for i in range(1, count + 1):
            name = f"nero_backup_202601{i:02d}_000000_ab0000{i:02d}.db"
            path = self.backup_dir / name
            _make_db(path, value=f"seed-{i}")
            names.append(name)

        return names

    async def _insert_rows(self, names):
        async with aiosqlite.connect(self.live_db) as db:
            for i, name in enumerate(names, start=1):
                await db.execute(
                    "INSERT INTO backup_log (filename, size_bytes, created_at) VALUES (?, ?, ?)",
                    (name, (self.backup_dir / name).stat().st_size, f"2026-01-{i:02d} 00:00:00"))
            await db.commit()

    async def _log_names(self):
        async with aiosqlite.connect(self.live_db) as db:
            rows = await (await db.execute(
                "SELECT filename FROM backup_log ORDER BY created_at DESC")).fetchall()
        return [r[0] for r in rows]

    async def _seed_uploaded(self, count=8, upload=True):
        names = self._seed(count)
        await self._insert_rows(names)
        if upload:
            for name in names:
                br.upload_backup(self.cfg, str(self.backup_dir / name))
        return names

    def _tamper(self, name):
        key = f"{self.cfg.backups_prefix}{name}.gz"
        head = _admin().head_object(Bucket=self.bucket, Key=key)
        body = _admin().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        _admin().put_object(Bucket=self.bucket, Key=key, Body=_flip(body),
                            Metadata=head["Metadata"])


class ContentVerificationTests(_BucketCase):
    async def test_valid_upload_is_confirmed_by_content(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        res = br.upload_backup(self.cfg, str(local))
        self.assertEqual(res["status"], "uploaded")
        self.assertTrue(br.is_confirmed(self.cfg, str(local)))

    async def test_corrupted_object_with_unchanged_metadata_is_not_confirmed(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        br.upload_backup(self.cfg, str(local))
        self._tamper(local.name)
        # Metadata still records the correct checksum: a HEAD-only check passes.
        key = f"{self.cfg.backups_prefix}{local.name}.gz"
        meta = _admin().head_object(Bucket=self.bucket, Key=key)["Metadata"]
        self.assertEqual(meta["src-sha256"], br._hashes(str(local))[0])
        self.assertFalse(br.is_confirmed(self.cfg, str(local)))
        # Re-upload must also refuse to report the corrupt copy as confirmed.
        with self.assertRaises(br.RemoteBackupError):
            br.upload_backup(self.cfg, str(local))

    async def test_missing_object_is_not_confirmed(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        self.assertFalse(br.is_confirmed(self.cfg, str(local)))

    async def test_bad_metadata_is_not_confirmed_even_with_valid_content(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        br.upload_backup(self.cfg, str(local))
        key = f"{self.cfg.backups_prefix}{local.name}.gz"
        head = _admin().head_object(Bucket=self.bucket, Key=key)
        body = _admin().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        bad_meta = dict(head["Metadata"])
        bad_meta["src-sha256"] = "0" * 64
        _admin().put_object(Bucket=self.bucket, Key=key, Body=body, Metadata=bad_meta)
        self.assertFalse(br.is_confirmed(self.cfg, str(local)))

    async def test_truncated_object_fails_confirmation(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        br.upload_backup(self.cfg, str(local))
        key = f"{self.cfg.backups_prefix}{local.name}.gz"
        head = _admin().head_object(Bucket=self.bucket, Key=key)
        body = _admin().get_object(Bucket=self.bucket, Key=key)["Body"].read()
        _admin().put_object(Bucket=self.bucket, Key=key, Body=body[: len(body) // 2],
                            Metadata=head["Metadata"])
        # Confirmation either returns False or raises a sanitized error;
        # both mean "not confirmed" to the prune gate (which catches).
        try:
            confirmed = br.is_confirmed(self.cfg, str(local))
        except br.RemoteBackupError:
            confirmed = False
        self.assertFalse(confirmed)

    async def test_prune_deletes_oldest_when_remote_content_verified(self):
        names = await self._seed_uploaded(8)
        with patch.object(backup_mod, "SECONDARY_BACKUP_DIR", None):
            await backup_mod._prune_old_backups(self.cfg, remote_required=True)
        self.assertFalse((self.backup_dir / names[0]).exists())
        self.assertNotIn(names[0], await self._log_names())
        self.assertEqual(len(await self._log_names()), 7)

    async def test_prune_keeps_everything_when_oldest_remote_corrupted(self):
        names = await self._seed_uploaded(8)
        self._tamper(names[0])
        secondary_copy = self.secondary_dir / names[0]
        secondary_copy.write_bytes((self.backup_dir / names[0]).read_bytes())
        with patch.object(backup_mod, "SECONDARY_BACKUP_DIR", str(self.secondary_dir)):
            await backup_mod._prune_old_backups(self.cfg, remote_required=True)
        self.assertTrue((self.backup_dir / names[0]).is_file())
        self.assertTrue(secondary_copy.is_file(), "secondary copy must also be kept")
        self.assertIn(names[0], await self._log_names())

    async def test_prune_keeps_secondary_when_primary_missing_and_remote_unverified(self):
        names = await self._seed_uploaded(8)
        self._tamper(names[0])
        secondary_copy = self.secondary_dir / names[0]
        secondary_copy.write_bytes((self.backup_dir / names[0]).read_bytes())
        (self.backup_dir / names[0]).unlink()
        with patch.object(backup_mod, "SECONDARY_BACKUP_DIR", str(self.secondary_dir)):
            await backup_mod._prune_old_backups(self.cfg, remote_required=True)
        self.assertTrue(secondary_copy.is_file(),
                        "the last local copy must survive unverified remote state")
        self.assertIn(names[0], await self._log_names())

    async def test_prune_deletes_secondary_when_primary_missing_and_remote_verified(self):
        names = await self._seed_uploaded(8)
        secondary_copy = self.secondary_dir / names[0]
        secondary_copy.write_bytes((self.backup_dir / names[0]).read_bytes())
        (self.backup_dir / names[0]).unlink()
        with patch.object(backup_mod, "SECONDARY_BACKUP_DIR", str(self.secondary_dir)):
            await backup_mod._prune_old_backups(self.cfg, remote_required=True)
        self.assertFalse(secondary_copy.exists())
        self.assertNotIn(names[0], await self._log_names())

    async def test_low_disk_still_prunes_verified_then_refuses_new_backup(self):
        names = await self._seed_uploaded(8)
        before = sorted(p.name for p in self.backup_dir.glob("*.db"))
        with patch.object(backup_mod, "SECONDARY_BACKUP_DIR", None), \
             patch.object(backup_mod, "MIN_FREE_BYTES_AFTER", 10 ** 15):
            with self.assertRaises(backup_mod.BackupSkipped):
                await backup_mod._do_backup()
        # Safe cleanup ran (oldest verified copy pruned) ...
        self.assertFalse((self.backup_dir / names[0]).exists())
        self.assertNotIn(names[0], await self._log_names())
        # ... but no new backup was created.
        after = sorted(p.name for p in self.backup_dir.glob("*.db"))
        self.assertEqual(after, [n for n in before if n != names[0]])

    async def test_unreachable_bucket_never_prunes_local_backups(self):
        names = await self._seed_uploaded(8)
        dead = _env(self.bucket, BACKUP_S3_ENDPOINT=f"http://127.0.0.1:{_free_port()}")
        with patch.dict(os.environ, dead), \
             patch.object(backup_mod, "SECONDARY_BACKUP_DIR", None):
            result = await backup_mod._do_backup()
        self.assertFalse(result["remote_ok"])
        for name in names:
            self.assertTrue((self.backup_dir / name).is_file(), name)


class LiveDatabaseProtectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.live_dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.live_db = self.live_dir / "nero.db"
        self.sentinels = {}
        for suffix in ("", "-wal", "-shm", "-journal"):
            content = f"LIVE-SENTINEL{suffix or '-main'}".encode() * 16
            target = Path(str(self.live_db) + suffix)
            target.write_bytes(content)
            self.sentinels[target] = content
        self.source = _make_db(Path(tempfile.mkdtemp(dir=_TMP.name)) / "source_backup.db")
        self.dummy_cfg = br.RemoteConfig(
            endpoint="https://t3.storageapi.dev", bucket="unused-bucket",
            access_key_id=ACCESS, secret_access_key=SECRET)

    def _assert_live_untouched(self):
        for path, content in self.sentinels.items():
            self.assertEqual(path.read_bytes(), content, f"{path} was modified!")
        names = {p.name for p in self.live_dir.iterdir()}
        self.assertEqual(names, {p.name for p in self.sentinels})

    async def test_restore_refuses_each_live_path_even_with_force(self):
        for suffix in ("", "-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                with self.assertRaises(ProtectedLiveDatabaseError):
                    await restore_sqlite_database(
                        str(self.source), str(self.live_db) + suffix,
                        force=True, confirm_stopped=True,
                        live_db_path=str(self.live_db))
                self._assert_live_untouched()

    def test_library_download_refuses_each_live_path_even_with_force(self):
        for suffix in ("", "-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                with self.assertRaises(br.RemoteBackupError):
                    br.download_backup(self.dummy_cfg, "backups/x.db.gz",
                                       str(self.live_db) + suffix, force=True,
                                       live_db_path=str(self.live_db))
                self._assert_live_untouched()

    def test_cli_download_refuses_live_paths_before_any_config(self):
        # No BACKUP_S3_* in env: protection must fire BEFORE config/network,
        # proven by the live-database wording of the refusal. The CLI
        # resolves the live path from the application DB configuration
        # (utils.db_config.DB_PATH), which we point at the fixture here.
        with patch.object(db_config, "DB_PATH", str(self.live_db)):
            for suffix in ("", "-wal", "-shm", "-journal"):
                with self.subTest(suffix=suffix):
                    args = SimpleNamespace(key="backups/x.db.gz",
                                           out=str(self.live_db) + suffix, force=True)
                    with self.assertRaises(SystemExit) as ctx:
                        bucket_cli.cmd_download(args)
                    self.assertIn("live database", str(ctx.exception).lower())
                    self._assert_live_untouched()

    async def test_restore_refuses_alias_representations_even_with_force(self):
        aliases = [
            str(self.live_dir / "sub" / ".." / "nero.db"),
            str(self.live_dir / "." / "nero.db"),
            str(self.live_dir / "sub" / ".." / "nero.db-wal"),
        ]
        link_dir = Path(_TMP.name) / "linked_live_dir_hardening"
        try:
            link_dir.symlink_to(self.live_dir, target_is_directory=True)
            aliases.append(str(link_dir / "nero.db"))
            aliases.append(str(link_dir / "nero.db-shm"))
        except OSError:
            pass
        link_file = Path(_TMP.name) / "linked_live_file_hardening.db"
        try:
            link_file.symlink_to(self.live_db)
            aliases.append(str(link_file))
        except OSError:
            pass
        original_cwd = os.getcwd()
        self.addCleanup(os.chdir, original_cwd)
        os.chdir(self.live_dir)
        aliases += ["nero.db", "./nero.db", "nero.db-journal"]
        for alias in aliases:
            with self.subTest(alias=alias):
                with self.assertRaises(ProtectedLiveDatabaseError):
                    await restore_sqlite_database(
                        str(self.source), alias, force=True, confirm_stopped=True,
                        live_db_path=str(self.live_db))
                self._assert_live_untouched()

    def test_protection_helper_allows_staging_but_blocks_sidecars(self):
        staging = assert_destination_not_live_database(
            str(self.live_dir / "staging" / "restored.db"),
            live_db_path=str(self.live_db))
        self.assertTrue(staging.endswith("restored.db"))
        with self.assertRaises(ProtectedLiveDatabaseError):
            assert_destination_not_live_database(
                str(self.live_db) + "-journal", live_db_path=str(self.live_db))

    async def test_restore_to_staging_directory_still_works(self):
        dest = Path(_TMP.name) / "staging-restore-hardening" / "restored.db"
        result = await restore_sqlite_database(
            str(self.source), str(dest), force=True, confirm_stopped=True,
            live_db_path=str(self.live_db))
        self.assertTrue(result["ok"])
        self.assertTrue((await verify_sqlite_database(str(dest)))["ok"])
        self._assert_live_untouched()


class StagingDownloadTests(_BucketCase):
    async def test_download_to_staging_installs_verified_sqlite(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        br.upload_backup(self.cfg, str(local))
        key = f"{self.cfg.backups_prefix}{local.name}.gz"
        dest = self.dir / "staging" / "downloaded.db"
        res = br.download_backup(self.cfg, key, str(dest), force=True,
                                 live_db_path=str(self.live_db))
        self.assertEqual(dest.read_bytes(), local.read_bytes())
        self.assertEqual(res["sha256"], br._hashes(str(local))[0])
        self.assertTrue((await verify_sqlite_database(str(dest)))["ok"])

    async def test_corrupted_download_is_never_installed(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db")
        br.upload_backup(self.cfg, str(local))
        self._tamper(local.name)
        dest = self.dir / "staging-bad" / "bad.db"
        with self.assertRaises(br.RemoteBackupError):
            br.download_backup(self.cfg, f"{self.cfg.backups_prefix}{local.name}.gz",
                               str(dest), force=True, live_db_path=str(self.live_db))
        self.assertFalse(dest.exists())


class DownloadTempFileSafetyTests(_BucketCase):
    """Planted symlinks, late destination swaps and concurrent downloads."""

    SUFFIXES = ("", "-wal", "-shm", "-journal")

    def setUp(self):
        self.prod = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.prod_db = self.prod / "nero.db"
        self.sentinels = {Path(str(self.prod_db) + s): f"LIVE{s}".encode() * 16
                          for s in self.SUFFIXES}
        for path, content in self.sentinels.items():
            path.write_bytes(content)

    def _upload(self, stamp="20260101_000000_ab000001", value="probe-value"):
        local = _make_db(self.dir / f"nero_backup_{stamp}.db", value)
        br.upload_backup(self.cfg, str(local))
        return local, f"{self.cfg.backups_prefix}{local.name}.gz"

    def _download(self, key, dest, **kw):
        return br.download_backup(self.cfg, key, str(dest),
                                  live_db_path=str(self.prod_db), **kw)

    def _assert_live_untouched(self):
        for path, content in self.sentinels.items():
            self.assertEqual(path.read_bytes(), content, f"{path} was modified!")
        self.assertEqual(set(self.prod.iterdir()), set(self.sentinels))

    def test_symlinks_at_old_temp_names_are_never_followed(self):
        local, key = self._upload()
        for temp_suffix in (".download.gz", ".download.part"):
            for target in self.sentinels:
                with self.subTest(temp=temp_suffix, target=target.name):
                    staging = Path(tempfile.mkdtemp(dir=self.dir))
                    dest = staging / "out.db"
                    planted = Path(str(dest) + temp_suffix)
                    planted.symlink_to(target)
                    self._download(key, dest)
                    self._assert_live_untouched()
                    self.assertEqual(dest.read_bytes(), local.read_bytes())
                    self.assertFalse(dest.is_symlink())
                    # Not ours: left exactly as found.
                    self.assertEqual(os.readlink(planted), str(target))
                    self.assertEqual(set(staging.iterdir()), {dest, planted})

    def test_destination_swapped_to_live_symlink_mid_download_is_refused(self):
        _, key = self._upload()
        real_fsync = os.fsync
        for force in (False, True):
            for target in self.sentinels:
                with self.subTest(force=force, target=target.name):
                    staging = Path(tempfile.mkdtemp(dir=self.dir))
                    dest = staging / "out.db"

                    def swap(fd):
                        real_fsync(fd)
                        dest.symlink_to(target)

                    with patch.object(br.os, "fsync", swap), \
                            self.assertRaisesRegex(br.RemoteBackupError, "live database"):
                        self._download(key, dest, force=force)
                    self._assert_live_untouched()
                    self.assertEqual(set(staging.iterdir()), {dest})  # temps cleaned

    def test_without_force_a_destination_created_mid_download_is_kept(self):
        _, key = self._upload()
        dest = self.dir / "staging" / "out.db"
        real_fsync = os.fsync

        def create(fd):
            real_fsync(fd)
            dest.write_bytes(b"someone else")

        with patch.object(br.os, "fsync", create), \
                self.assertRaisesRegex(br.RemoteBackupError, "Destination exists"):
            self._download(key, dest)
        self.assertEqual(dest.read_bytes(), b"someone else")
        self.assertEqual(list(dest.parent.iterdir()), [dest])

    def _race(self, keys, dest, force):
        # Both threads must finish writing temps before either one installs.
        barrier = threading.Barrier(len(keys), timeout=30)
        real_fsync = os.fsync

        def wait(fd):
            real_fsync(fd)
            barrier.wait()

        def run(key):
            try:
                return self._download(key, dest, force=force)
            except br.RemoteBackupError as exc:
                return exc

        with patch.object(br.os, "fsync", wait), ThreadPoolExecutor(len(keys)) as pool:
            return list(pool.map(run, keys))

    def test_concurrent_downloads_to_one_destination(self):
        a, key_a = self._upload("20260101_000000_ab000001", "A" * 5000)
        b, key_b = self._upload("20260102_000000_ab000002", "B" * 9000)
        for force in (True, False):
            with self.subTest(force=force):
                staging = Path(tempfile.mkdtemp(dir=self.dir))
                dest = staging / "out.db"
                results = self._race([key_a, key_b], dest, force)
                errors = [r for r in results if isinstance(r, Exception)]
                self.assertEqual(len(errors), 0 if force else 1, errors)
                if not force:
                    self.assertIn("Destination exists", str(errors[0]))
                    winner = next(r for r in results if isinstance(r, dict))
                    self.assertEqual(br._hashes(str(dest))[0], winner["sha256"])
                self.assertIn(dest.read_bytes(), (a.read_bytes(), b.read_bytes()))
                self.assertEqual(list(staging.iterdir()), [dest])


def _make_rows(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t(v)")
    db.executemany("INSERT INTO t VALUES (?)", [(value * 300,) for _ in range(200)])
    db.commit()
    return db


def _leave_hot_journal(path):
    """Leave the rollback journal a process killed mid-write would leave."""
    db = _make_rows(path, "O")
    db.execute("PRAGMA cache_size=1")
    db.execute("BEGIN")
    db.execute("UPDATE t SET v = v || 'x'")
    journal = Path(f"{path}-journal")
    saved = journal.read_bytes()
    db.rollback()
    db.close()
    journal.write_bytes(saved)


class RestoreSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.live_db = self.dir / "live.db"
        self.live_db.write_bytes(b"LIVE" * 16)
        self.source = self.dir / "source.db"
        _make_rows(self.source, "N").close()
        self.dest = self.dir / "staging" / "out.db"
        self.dest.parent.mkdir()

    async def _restore(self, **kw):
        return await restore_sqlite_database(
            str(self.source), str(self.dest), confirm_stopped=True,
            live_db_path=str(self.live_db), **kw)

    def _values(self):
        db = sqlite3.connect(self.dest)
        try:
            return db.execute("SELECT substr(v,1,1), COUNT(*) FROM t GROUP BY 1").fetchall()
        finally:
            db.close()

    async def test_journal_tmp_symlinks_are_never_followed(self):
        for suffix in ("", "-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                target = Path(f"{self.live_db}{suffix}")
                target.write_bytes(b"LIVE" * 16)
                planted = Path(f"{self.dest}.restore-journal.json.tmp")
                planted.symlink_to(target)
                await self._restore(force=True)
                self.assertEqual(target.read_bytes(), b"LIVE" * 16)
                self.assertEqual(os.readlink(planted), str(target))
                self.assertEqual(set(self.dest.parent.iterdir()), {self.dest, planted})
                planted.unlink()

    async def test_stale_hot_journal_is_not_applied_to_restored_database(self):
        _leave_hot_journal(self.dest)
        await self._restore(force=True)
        self.assertEqual(self._values(), [("N", 200)])
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    async def test_failed_replace_puts_old_database_and_journal_back(self):
        _leave_hot_journal(self.dest)
        journal = Path(f"{self.dest}-journal")
        before = (self.dest.read_bytes(), journal.read_bytes())
        real_replace = os.replace

        def fail(src, dst):
            if os.path.basename(src).startswith(".nilive-restore-"):
                raise OSError("boom")
            real_replace(src, dst)

        with patch.object(os, "replace", fail), self.assertRaisesRegex(OSError, "boom"):
            await self._restore(force=True)
        self.assertEqual((self.dest.read_bytes(), journal.read_bytes()), before)

    async def test_without_force_a_destination_created_mid_restore_is_kept(self):
        real_fsync = os.fsync

        def create(fd):
            real_fsync(fd)
            if not self.dest.exists():
                self.dest.write_bytes(b"someone else")

        with patch.object(os, "fsync", create), self.assertRaises(FileExistsError):
            await self._restore()
        self.assertEqual(self.dest.read_bytes(), b"someone else")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])


class CliDownloadKeepsPreviousTests(_BucketCase):
    def _upload(self, name, data=None):
        local = self.dir / name
        if data is None:
            _make_db(local, "from-bucket")
        else:
            local.write_bytes(data)
        br.upload_backup(self.cfg, str(local))
        return f"{self.cfg.backups_prefix}{name}.gz"

    def _cli(self, key, out):
        bucket_cli._download_and_check(self.cfg, key, str(out), True)

    def test_force_keeps_previous_file_when_integrity_check_fails(self):
        garbage = self._upload("nero_backup_20260101_000000_ab000001.db", b"not sqlite" * 200)
        good = self._upload("nero_backup_20260102_000000_ab000002.db")

        async def not_ok(path):
            return {"ok": False, "results": ["row 1 missing from index"]}

        for label, key, ctx in (
                ("check raises", garbage, contextlib.nullcontext()),
                ("check not ok", good,
                 patch.object(bucket_cli, "verify_sqlite_database", not_ok))):
            with self.subTest(label):
                staging = Path(tempfile.mkdtemp(dir=self.dir))
                out = _make_db(staging / "prev.db", "previous")
                before = out.read_bytes()
                with ctx, self.assertRaises(br.RemoteBackupError):
                    self._cli(key, out)
                self.assertEqual(out.read_bytes(), before)
                self.assertEqual(list(staging.iterdir()), [out])

    def test_stale_sidecar_beside_destination_is_refused_and_kept(self):
        key = self._upload("nero_backup_20260101_000000_ab000001.db")
        for suffix in ("-wal", "-journal"):
            with self.subTest(suffix):
                staging = Path(tempfile.mkdtemp(dir=self.dir))
                out = _make_db(staging / "prev.db", "previous")
                sidecar = Path(f"{out}{suffix}")
                sidecar.write_bytes(b"stale")
                before = out.read_bytes()
                with self.assertRaisesRegex(br.RemoteBackupError, "sidecar"):
                    self._cli(key, out)
                self.assertEqual((out.read_bytes(), sidecar.read_bytes()), (before, b"stale"))


def _probe_value(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT value FROM probe").fetchone()[0]
    finally:
        db.close()


class RestoreJournalTrustTests(unittest.IsolatedAsyncioTestCase):
    """The journal is input from disk: nothing outside this destination's own
    rollback directory may ever be moved or deleted because of it."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.live_db = self.dir / "live.db"
        self.source = self.dir / "source.db"
        _make_db(self.source, "new")

    def _case(self):
        root = Path(tempfile.mkdtemp(dir=self.dir)) / "staging"
        root.mkdir()
        dest = _make_db(root / "out.db", "current")
        return root, dest, Path(f"{dest}.restore-journal.json")

    def _victim(self, path):
        path.mkdir(parents=True, exist_ok=True)
        (path / "keep.txt").write_text("keep")
        (path / "main").write_bytes(b"planted")
        return path

    def _rollback_name(self, dest):
        return f".{dest.name}.restore-{uuid.uuid4().hex}"

    async def _restore(self, dest):
        return await restore_sqlite_database(
            str(self.source), str(dest), force=True, confirm_stopped=True,
            live_db_path=str(self.live_db))

    async def _assert_refused(self, dest, journal, victim=None):
        before = dest.read_bytes()
        planted = journal.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "Untrusted restore journal"):
            await self._restore(dest)
        self.assertEqual(dest.read_bytes(), before)
        self.assertEqual(journal.read_bytes(), planted)  # kept for the operator
        if victim is not None:
            self.assertEqual((victim / "keep.txt").read_text(), "keep")
            self.assertEqual((victim / "main").read_bytes(), b"planted")

    async def test_untrusted_rollback_dir_is_refused(self):
        cases = {
            "absolute outside": lambda r, d: (v := self._victim(r.parent / "out"), str(v)),
            "relative": lambda r, d: (v := self._victim(r / "rel"), os.path.relpath(v)),
            "traversal": lambda r, d: (v := self._victim(r.parent / "trav"), f"{r}/../trav"),
            "wrong name inside root": lambda r, d: (v := self._victim(r / "data"), str(v)),
            "other destination": lambda r, d: (
                v := self._victim(r / f".other.db.restore-{uuid.uuid4().hex}"), str(v)),
            "nested": lambda r, d: (
                v := self._victim(r / "sub" / self._rollback_name(d)), str(v)),
            "destination folder itself": lambda r, d: (self._victim(r), str(r)),
        }
        for label, build in cases.items():
            for phase in ("prepared", "committed"):
                with self.subTest(label, phase=phase):
                    root, dest, journal = self._case()
                    victim, value = build(root, dest)
                    journal.write_text(json.dumps(
                        {"destination": str(dest), "rollback_dir": value, "phase": phase}))
                    await self._assert_refused(dest, journal, victim)

    async def test_symlinked_rollback_dir_is_refused(self):
        for phase in ("prepared", "committed"):
            with self.subTest(phase):
                root, dest, journal = self._case()
                victim = self._victim(root.parent / "victim")
                link = root / self._rollback_name(dest)
                link.symlink_to(victim)
                journal.write_text(json.dumps(
                    {"destination": str(dest), "rollback_dir": str(link), "phase": phase}))
                await self._assert_refused(dest, journal, victim)

    async def test_symlink_inside_rollback_dir_is_not_moved_to_destination(self):
        self.live_db.write_bytes(b"LIVE")
        for suffix in ("", "-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                root, dest, journal = self._case()
                rollback = root / self._rollback_name(dest)
                rollback.mkdir()
                (rollback / f"main{suffix}").symlink_to(self.live_db)
                journal.write_text(json.dumps(
                    {"destination": str(dest), "rollback_dir": str(rollback),
                     "phase": "prepared"}))
                await self._assert_refused(dest, journal)
                self.assertFalse(dest.is_symlink())
                self.assertEqual(self.live_db.read_bytes(), b"LIVE")

    async def test_malformed_journal_is_refused(self):
        root, dest, journal = self._case()
        good = {"destination": str(dest), "phase": "prepared",
                "rollback_dir": str(root / self._rollback_name(dest))}
        bad = ["not json", "[]", "{}", json.dumps({**good, "rollback_dir": 7}),
               json.dumps({**good, "phase": "other"}),
               json.dumps({**good, "destination": "/elsewhere"})]
        for text in bad:
            with self.subTest(text[:60]):
                journal.write_text(text)
                await self._assert_refused(dest, journal)

    async def test_symlinked_journal_is_refused(self):
        for exists in (True, False):
            with self.subTest(target_exists=exists):
                root, dest, journal = self._case()
                target = root.parent / "elsewhere.json"
                if exists:
                    target.write_text("{}")
                journal.symlink_to(target)
                before = dest.read_bytes()
                with self.assertRaisesRegex(RuntimeError, "Untrusted restore journal"):
                    await self._restore(dest)
                self.assertEqual(dest.read_bytes(), before)
                self.assertTrue(journal.is_symlink())

    async def test_genuine_journal_still_recovers(self):
        for phase in ("prepared", "committed"):
            with self.subTest(phase):
                root, dest, journal = self._case()
                rollback = root / self._rollback_name(dest)
                rollback.mkdir()
                _make_db(rollback / "main", "saved")
                journal.write_text(json.dumps(
                    {"destination": str(dest), "rollback_dir": str(rollback),
                     "phase": phase}))
                real = br_restore.verify_sqlite_database
                seen = []

                async def spy(path):
                    if not seen:  # first call happens right after recovery
                        seen.append(_probe_value(dest))
                    return await real(path)

                with patch.object(br_restore, "verify_sqlite_database", spy):
                    await self._restore(dest)
                self.assertEqual(seen, ["saved" if phase == "prepared" else "current"])
                self.assertEqual(_probe_value(dest), "new")
                # A database was in the way or "committed": nothing is deleted.
                self.assertEqual(sorted(root.iterdir()), sorted([dest, rollback]))


class RestoreRecoveryNeverDestroysTests(unittest.IsolatedAsyncioTestCase):
    """A tampered ``phase`` passes every journal check, so recovery itself must
    never delete or overwrite a database file."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.source = self.dir / "source.db"
        _make_db(self.source, "new")
        self.root = self.dir / "staging"
        self.root.mkdir()
        self.dest = self.root / "out.db"
        self.rollback = self.root / f".out.db.restore-{uuid.uuid4().hex}"
        self.rollback.mkdir()
        self.journal = Path(f"{self.dest}.restore-journal.json")

    def _journal(self, phase):
        self.journal.write_text(json.dumps(
            {"destination": str(self.dest), "rollback_dir": str(self.rollback),
             "phase": phase}))

    def _recover(self):
        br_restore._recover_interrupted_restore(str(self.dest))

    def _all_contents(self):
        return sorted(p.read_bytes() for p in self.root.rglob("*") if p.is_file()
                      and p != self.journal)

    def test_tampered_phase_cannot_destroy_either_copy(self):
        for phase in ("committed", "prepared"):
            with self.subTest(phase):
                self.rollback.mkdir(exist_ok=True)
                for old in self.rollback.iterdir():
                    old.unlink()
                self.dest.write_bytes(b"CURRENT")
                (self.rollback / "main").write_bytes(b"PREVIOUS")
                self._journal(phase)
                self._recover()
                self.assertEqual(self._all_contents(), [b"CURRENT", b"PREVIOUS"])
                self.assertFalse(self.journal.exists())

    def test_new_sidecars_are_not_left_beside_the_recovered_database(self):
        self.dest.write_bytes(b"NEW")
        Path(f"{self.dest}-wal").write_bytes(b"NEW-WAL")
        (self.rollback / "main").write_bytes(b"OLD")
        self._journal("prepared")
        self._recover()
        self.assertEqual(self.dest.read_bytes(), b"OLD")
        self.assertFalse(Path(f"{self.dest}-wal").exists())
        self.assertEqual(self._all_contents(), [b"NEW", b"NEW-WAL", b"OLD"])

    def test_recovery_killed_midway_can_be_run_again(self):
        saved = {"": b"OLD", "-wal": b"OLD-WAL", "-journal": b"OLD-J"}
        real = os.rename
        for stop_at in range(1, 5):
            with self.subTest(stop_at=stop_at):
                self.rollback.mkdir(exist_ok=True)
                for path in [*self.rollback.iterdir(),
                             *(p for p in self.root.iterdir() if p.is_file())]:
                    path.unlink()
                self.dest.write_bytes(b"NEW")
                for suffix, data in saved.items():
                    (self.rollback / f"main{suffix}").write_bytes(data)
                self._journal("prepared")
                calls = []

                def dying(a, b):
                    calls.append(a)
                    if len(calls) == stop_at:
                        raise KeyboardInterrupt
                    real(a, b)

                with patch.object(os, "rename", dying), self.assertRaises(KeyboardInterrupt):
                    self._recover()
                self._recover()
                for suffix, data in saved.items():
                    self.assertEqual(Path(f"{self.dest}{suffix}").read_bytes(), data)
                self.assertIn(b"NEW", self._all_contents())


class RestoreConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.source = self.dir / "source.db"
        _make_db(self.source, "new")
        self.dest = _make_db(self.dir / "staging" / "out.db", "current")

    def _restore(self):
        return restore_sqlite_database(
            str(self.source), str(self.dest), force=True, confirm_stopped=True,
            live_db_path=str(self.dir / "live.db"))

    async def test_second_restore_is_refused_while_first_is_running(self):
        results = await asyncio.gather(
            self._restore(), self._restore(), return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        self.assertEqual(len(errors), 1, results)
        self.assertIn("Another restore", str(errors[0]))
        self.assertEqual(_probe_value(self.dest), "new")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    async def test_lock_held_by_another_process_blocks_recovery_too(self):
        code = ("import fcntl,os,sys;fd=os.open(sys.argv[1],os.O_RDONLY);"
                "fcntl.flock(fd,fcntl.LOCK_EX);print('ok',flush=True);sys.stdin.read()")
        holder = subprocess.Popen(
            [sys.executable, "-c", code, str(self.dest.parent)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(holder.stdout.readline().strip(), b"ok")
            journal = Path(f"{self.dest}.restore-journal.json")
            journal.write_text("in progress elsewhere")
            with self.assertRaisesRegex(RuntimeError, "Another restore"):
                await self._restore()
            self.assertEqual(journal.read_text(), "in progress elsewhere")
            self.assertEqual(_probe_value(self.dest), "current")
            journal.unlink()
        finally:
            holder.communicate(timeout=10)
        await self._restore()  # released when the holder exits
        self.assertEqual(_probe_value(self.dest), "new")


# ---------------------------------------------------------------- sidecar validation
SIDECARS = ("-wal", "-shm", "-journal")


def _plant(kind, sidecar, scratch):
    """Create one kind of unsafe sidecar at ``sidecar``; return what to verify."""
    sidecar = Path(sidecar)
    scratch = Path(scratch)
    empty = scratch / f"empty-target-{uuid.uuid4().hex[:6]}"
    empty.write_bytes(b"")
    full = scratch / f"full-target-{uuid.uuid4().hex[:6]}"
    full.write_bytes(b"TARGET-MUST-SURVIVE")
    if kind == "dangling symlink":
        sidecar.symlink_to(scratch / f"missing-{uuid.uuid4().hex[:6]}")
    elif kind == "symlink to empty file":
        sidecar.symlink_to(empty)
    elif kind == "symlink to non-empty file":
        sidecar.symlink_to(full)
    elif kind == "symlink to directory":
        sidecar.symlink_to(scratch)
    elif kind == "directory":
        sidecar.mkdir()
    elif kind == "fifo":
        os.mkfifo(sidecar)
    else:  # pragma: no cover
        raise AssertionError(kind)
    return {"empty": empty, "full": full}


UNSAFE_KINDS = ("dangling symlink", "symlink to empty file", "symlink to non-empty file",
                "symlink to directory", "directory", "fifo")


def _snapshot(path):
    """What a sidecar looked like, without following links."""
    info = os.lstat(path)
    return (info.st_mode, os.readlink(path) if os.path.islink(path) else None)


class SidecarHelperTests(unittest.TestCase):
    """assert_destination_sidecars_safe: lstat semantics, nothing is followed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.dest = self.dir / "out.db"

    def test_absent_and_empty_regular_sidecars_pass_in_both_modes(self):
        br_restore.assert_destination_sidecars_safe(self.dest, refuse_nonempty=True)
        for suffix in SIDECARS:
            Path(f"{self.dest}{suffix}").write_bytes(b"")
        for refuse in (True, False):
            br_restore.assert_destination_sidecars_safe(self.dest, refuse_nonempty=refuse)

    def test_missing_parent_directory_is_not_an_error(self):
        br_restore.assert_destination_sidecars_safe(
            self.dir / "no" / "such" / "out.db", refuse_nonempty=True)

    def test_every_unsafe_kind_is_refused_for_every_sidecar_in_both_modes(self):
        for suffix in SIDECARS:
            for kind in UNSAFE_KINDS:
                for refuse in (True, False):
                    with self.subTest(suffix=suffix, kind=kind, refuse_nonempty=refuse):
                        folder = Path(tempfile.mkdtemp(dir=self.dir))
                        dest = folder / "out.db"
                        sidecar = Path(f"{dest}{suffix}")
                        _plant(kind, sidecar, folder)
                        before = _snapshot(sidecar)
                        with self.assertRaisesRegex(br_restore.UnsafeSidecarError, "sidecar"):
                            br_restore.assert_destination_sidecars_safe(
                                dest, refuse_nonempty=refuse)
                        self.assertEqual(_snapshot(sidecar), before)

    def test_non_empty_regular_sidecar_depends_on_mode(self):
        for suffix in SIDECARS:
            with self.subTest(suffix=suffix):
                folder = Path(tempfile.mkdtemp(dir=self.dir))
                dest = folder / "out.db"
                Path(f"{dest}{suffix}").write_bytes(b"data")
                with self.assertRaisesRegex(br_restore.UnsafeSidecarError, "sidecar"):
                    br_restore.assert_destination_sidecars_safe(dest, refuse_nonempty=True)
                br_restore.assert_destination_sidecars_safe(dest, refuse_nonempty=False)

    def test_uninspectable_sidecar_fails_closed(self):
        def boom(path, *a, **k):
            raise PermissionError(13, "Permission denied")

        with patch.object(br_restore.os, "lstat", boom), \
                self.assertRaisesRegex(br_restore.UnsafeSidecarError, "Cannot inspect"):
            br_restore.assert_destination_sidecars_safe(self.dest, refuse_nonempty=False)

    def test_nothing_is_opened_or_followed(self):
        # A FIFO would hang an open(); a link target must never be touched.
        _plant("fifo", f"{self.dest}-wal", self.dir)
        with patch("builtins.open", side_effect=AssertionError("opened a sidecar")), \
                patch.object(br_restore.os, "stat",
                             side_effect=AssertionError("followed a sidecar")):
            with self.assertRaises(br_restore.UnsafeSidecarError):
                br_restore.assert_destination_sidecars_safe(self.dest, refuse_nonempty=True)


class DownloadSidecarValidationTests(_BucketCase):
    """download_backup (and --force) vs unsafe/regular -wal/-shm/-journal."""

    def setUp(self):
        self.prod = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.prod_db = self.prod / "nero.db"
        self.sentinels = {Path(str(self.prod_db) + s): f"LIVE{s}".encode() * 16
                          for s in ("",) + SIDECARS}
        for path, content in self.sentinels.items():
            path.write_bytes(content)

    def _assert_live_untouched(self):
        for path, content in self.sentinels.items():
            self.assertEqual(path.read_bytes(), content, f"{path} was modified!")
        self.assertEqual(set(self.prod.iterdir()), set(self.sentinels))

    def _upload(self):
        local = _make_db(self.dir / "nero_backup_20260101_000000_ab000001.db", "from-bucket")
        br.upload_backup(self.cfg, str(local))
        return local, f"{self.cfg.backups_prefix}{local.name}.gz"

    def _download(self, key, dest, **kw):
        return br.download_backup(self.cfg, key, str(dest),
                                  live_db_path=str(self.prod_db), **kw)

    def test_unsafe_sidecars_are_refused_before_any_network_even_with_force(self):
        local, key = self._upload()
        for suffix in SIDECARS:
            for kind in UNSAFE_KINDS:
                for force, existing in ((True, True), (False, False), (True, False)):
                    with self.subTest(suffix=suffix, kind=kind, force=force, existing=existing):
                        staging = Path(tempfile.mkdtemp(dir=self.dir))
                        dest = staging / "out.db"
                        if existing:
                            _make_db(dest, "previous")
                        before_main = dest.read_bytes() if existing else None
                        sidecar = Path(f"{dest}{suffix}")
                        targets = _plant(kind, sidecar, staging)
                        before = _snapshot(sidecar)
                        listing = set(staging.iterdir())
                        with patch.object(br, "_client",
                                          side_effect=AssertionError("network used")), \
                                self.assertRaisesRegex(br.RemoteBackupError, "sidecar"):
                            self._download(key, dest, force=force)
                        self.assertEqual(_snapshot(sidecar), before)
                        self.assertEqual(targets["full"].read_bytes(), b"TARGET-MUST-SURVIVE")
                        self.assertEqual(targets["empty"].read_bytes(), b"")
                        self.assertEqual(set(staging.iterdir()), listing)
                        if existing:
                            self.assertEqual(dest.read_bytes(), before_main)
                        else:
                            self.assertFalse(dest.exists())
                        self._assert_live_untouched()

    def test_regular_non_empty_sidecars_including_shm_are_refused_and_kept(self):
        local, key = self._upload()
        for suffix in SIDECARS:
            for force, existing in ((True, True), (False, False)):
                with self.subTest(suffix=suffix, force=force, existing=existing):
                    staging = Path(tempfile.mkdtemp(dir=self.dir))
                    dest = staging / "out.db"
                    if existing:
                        _make_db(dest, "previous")
                    before = dest.read_bytes() if existing else None
                    sidecar = Path(f"{dest}{suffix}")
                    sidecar.write_bytes(b"stale-sidecar")
                    with self.assertRaisesRegex(br.RemoteBackupError, "sidecar"):
                        self._download(key, dest, force=force)
                    self.assertEqual(sidecar.read_bytes(), b"stale-sidecar")
                    if existing:
                        self.assertEqual(dest.read_bytes(), before)
                    else:
                        self.assertFalse(dest.exists())

    def test_empty_regular_sidecars_do_not_block_a_download(self):
        local, key = self._upload()
        staging = Path(tempfile.mkdtemp(dir=self.dir))
        dest = staging / "out.db"
        for suffix in SIDECARS:
            Path(f"{dest}{suffix}").write_bytes(b"")
        self._download(key, dest)
        self.assertEqual(dest.read_bytes(), local.read_bytes())
        for suffix in SIDECARS:
            self.assertEqual(Path(f"{dest}{suffix}").read_bytes(), b"")

    def test_sidecar_symlinked_at_live_database_cannot_be_used_with_force(self):
        local, key = self._upload()
        for suffix in SIDECARS:
            live_sidecar = Path(str(self.prod_db) + suffix)
            with self.subTest(suffix=suffix):
                staging = Path(tempfile.mkdtemp(dir=self.dir))
                dest = staging / "out.db"
                _make_db(dest, "previous")
                Path(f"{dest}{suffix}").symlink_to(live_sidecar)
                with self.assertRaisesRegex(br.RemoteBackupError, "sidecar"):
                    self._download(key, dest, force=True)
                self._assert_live_untouched()
        # ...and the destination protection itself still wins over force.
        for suffix in ("",) + SIDECARS:
            with self.subTest(live=suffix), \
                    self.assertRaises(br.RemoteBackupError):
                self._download(key, Path(str(self.prod_db) + suffix), force=True)
            self._assert_live_untouched()

    def test_sidecar_planted_during_download_is_caught_before_install(self):
        local, key = self._upload()
        for suffix in SIDECARS:
            for kind in ("dangling symlink", "symlink to empty file"):
                with self.subTest(suffix=suffix, kind=kind):
                    staging = Path(tempfile.mkdtemp(dir=self.dir))
                    dest = staging / "out.db"
                    _make_db(dest, "previous")
                    before = dest.read_bytes()

                    def plant(db_tmp, dest=dest, suffix=suffix, kind=kind, staging=staging):
                        _plant(kind, f"{dest}{suffix}", staging)

                    with self.assertRaisesRegex(br.RemoteBackupError, "sidecar"):
                        self._download(key, dest, force=True, validate=plant)
                    self.assertEqual(dest.read_bytes(), before)
                    self.assertTrue(os.path.islink(f"{dest}{suffix}"))


class RestoreSidecarValidationTests(unittest.IsolatedAsyncioTestCase):
    """restore_sqlite_database (--force) vs unsafe/regular sidecars."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=_TMP.name))
        self.live_db = self.dir / "live.db"
        self.live = {Path(str(self.live_db) + s): f"LIVE{s}".encode() * 16
                     for s in ("",) + SIDECARS}
        for path, content in self.live.items():
            path.write_bytes(content)
        self.source = self.dir / "source.db"
        _make_rows(self.source, "N").close()
        self.root = self.dir / "staging"
        self.root.mkdir()
        self.dest = self.root / "out.db"

    def _assert_live_untouched(self):
        for path, content in self.live.items():
            self.assertEqual(path.read_bytes(), content, f"{path} was modified!")

    async def _restore(self, **kw):
        return await restore_sqlite_database(
            str(self.source), str(self.dest), confirm_stopped=True,
            live_db_path=str(self.live_db), **kw)

    def _values(self):
        db = sqlite3.connect(self.dest)
        try:
            return db.execute("SELECT substr(v,1,1), COUNT(*) FROM t GROUP BY 1").fetchall()
        finally:
            db.close()

    async def test_unsafe_sidecars_are_refused_before_any_database_is_opened(self):
        async def opened(path):
            raise AssertionError("a database was opened before sidecar validation")

        for suffix in SIDECARS:
            for kind in UNSAFE_KINDS:
                for existing in (True, False):
                    with self.subTest(suffix=suffix, kind=kind, existing_main=existing):
                        shutil.rmtree(self.root)
                        self.root.mkdir()
                        if existing:
                            _make_rows(self.dest, "O").close()
                        before_main = self.dest.read_bytes() if existing else None
                        sidecar = Path(f"{self.dest}{suffix}")
                        targets = _plant(kind, sidecar, self.root)
                        before = _snapshot(sidecar)
                        listing = set(self.root.iterdir())
                        with patch.object(br_restore, "verify_sqlite_database", opened), \
                                patch.object(br_restore.aiosqlite, "connect",
                                             side_effect=AssertionError("db opened")), \
                                self.assertRaisesRegex(br_restore.UnsafeSidecarError, "sidecar"):
                            await self._restore(force=True)
                        self.assertEqual(_snapshot(sidecar), before)
                        self.assertEqual(targets["full"].read_bytes(), b"TARGET-MUST-SURVIVE")
                        self.assertEqual(targets["empty"].read_bytes(), b"")
                        # No temp db, rollback dir or journal was created.
                        self.assertEqual(set(self.root.iterdir()), listing)
                        if existing:
                            self.assertEqual(self.dest.read_bytes(), before_main)
                        else:
                            self.assertFalse(self.dest.exists())
                        self._assert_live_untouched()

    async def test_sidecar_symlinked_at_live_database_is_refused_even_with_force(self):
        for suffix in SIDECARS:
            with self.subTest(suffix=suffix):
                shutil.rmtree(self.root)
                self.root.mkdir()
                _make_rows(self.dest, "O").close()
                Path(f"{self.dest}{suffix}").symlink_to(Path(str(self.live_db) + suffix))
                with self.assertRaisesRegex(br_restore.UnsafeSidecarError, "sidecar"):
                    await self._restore(force=True)
                self._assert_live_untouched()
        for suffix in ("",) + SIDECARS:  # existing protection is unchanged
            with self.subTest(live=suffix), self.assertRaises(ProtectedLiveDatabaseError):
                await restore_sqlite_database(
                    str(self.source), str(self.live_db) + suffix, force=True,
                    confirm_stopped=True, live_db_path=str(self.live_db))
            self._assert_live_untouched()

    async def test_sidecar_planted_after_the_copy_is_caught_before_anything_moves(self):
        for suffix in SIDECARS:
            for kind in ("dangling symlink", "symlink to empty file"):
                with self.subTest(suffix=suffix, kind=kind):
                    shutil.rmtree(self.root)
                    self.root.mkdir()
                    _make_rows(self.dest, "O").close()
                    before_main = self.dest.read_bytes()
                    real_fsync = os.fsync
                    planted = []

                    def plant(fd, suffix=suffix, kind=kind):
                        real_fsync(fd)
                        if not planted:  # first fsync: the restored temp file
                            planted.append(True)
                            _plant(kind, f"{self.dest}{suffix}", self.root)

                    with patch.object(os, "fsync", plant), \
                            self.assertRaisesRegex(br_restore.UnsafeSidecarError, "sidecar"):
                        await self._restore(force=True)
                    self.assertEqual(self.dest.read_bytes(), before_main)
                    self.assertTrue(os.path.islink(f"{self.dest}{suffix}"))
                    leftovers = {p.name for p in self.root.iterdir()}
                    self.assertFalse([n for n in leftovers if "restore" in n], leftovers)

    async def test_regular_sidecars_of_the_replaced_database_are_still_moved_and_restored(self):
        # Reviewed behaviour, kept: with a main file in place and --force, its own
        # sidecars (-shm included) go to the rollback dir and are not paired with
        # the restored database.
        for suffix in SIDECARS:
            with self.subTest(suffix=suffix):
                shutil.rmtree(self.root)
                self.root.mkdir()
                _make_rows(self.dest, "O").close()
                Path(f"{self.dest}{suffix}").write_bytes(b"OLD-SIDECAR")
                await self._restore(force=True)
                self.assertEqual(self._values(), [("N", 200)])
                self.assertEqual(list(self.root.iterdir()), [self.dest])

    async def test_regular_sidecar_is_put_back_if_the_replace_fails(self):
        for suffix in SIDECARS:
            with self.subTest(suffix=suffix):
                shutil.rmtree(self.root)
                self.root.mkdir()
                _make_rows(self.dest, "O").close()
                sidecar = Path(f"{self.dest}{suffix}")
                sidecar.write_bytes(b"OLD-SIDECAR")
                before = self.dest.read_bytes()
                real_replace = os.replace

                def fail(src, dst):
                    if os.path.basename(src).startswith(".nilive-restore-"):
                        raise OSError("boom")
                    real_replace(src, dst)

                with patch.object(os, "replace", fail), self.assertRaisesRegex(OSError, "boom"):
                    await self._restore(force=True)
                self.assertEqual((self.dest.read_bytes(), sidecar.read_bytes()),
                                 (before, b"OLD-SIDECAR"))

    async def test_orphan_non_empty_sidecar_without_a_main_file_is_refused_and_kept(self):
        for suffix in SIDECARS:
            with self.subTest(suffix=suffix):
                shutil.rmtree(self.root)
                self.root.mkdir()
                sidecar = Path(f"{self.dest}{suffix}")
                sidecar.write_bytes(b"ORPHAN-DATA")
                for force in (True, False):
                    with self.assertRaisesRegex(br_restore.UnsafeSidecarError, "sidecar"):
                        await self._restore(force=force)
                    self.assertEqual(sidecar.read_bytes(), b"ORPHAN-DATA")
                    self.assertEqual(list(self.root.iterdir()), [sidecar])

    async def test_empty_orphan_sidecars_do_not_block_a_restore(self):
        for suffix in SIDECARS:
            Path(f"{self.dest}{suffix}").write_bytes(b"")
        await self._restore()
        self.assertEqual(self._values(), [("N", 200)])


class MinFreeMbParsingTests(unittest.TestCase):
    def test_parse_valid_and_invalid_values(self):
        parse = backup_mod._parse_backup_min_free_mb
        default = backup_mod.DEFAULT_MIN_FREE_MB
        self.assertEqual(default, 32)
        cases = [
            ("250", 250), (" 42 ", 42), ("+7", 7), ("1", 1),
            ("999999999999999999999", 999999999999999999999),
            (None, default), ("", default), ("   ", default),
            ("abc", default), ("12.5", default), ("10MB", default),
            ("-5", default), ("0", default), ("-0", default),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(parse(raw), expected)

    def test_module_level_threshold_matches_parser(self):
        self.assertEqual(backup_mod.MIN_FREE_BYTES_AFTER,
                         backup_mod.MIN_FREE_MB * 1024 * 1024)

    def test_module_import_is_safe_with_malformed_env(self):
        default = backup_mod.DEFAULT_MIN_FREE_MB
        cases = [("bogus", default), ("-25", default), ("", default), ("250", 250)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                env = dict(os.environ)
                env.update({
                    "PYTHONPATH": str(ROOT),
                    "DATABASE_PATH": str(Path(_TMP.name) / "import-check.db"),
                    "OWNER_ID": "999",
                    "BACKUP_MIN_FREE_MB": raw,
                })
                for k in [k for k in env if k.startswith("BACKUP_S3_")]:
                    env.pop(k, None)
                proc = subprocess.run(
                    [sys.executable, "-c",
                     "import cogs.backup as m; print('MINFREE=' + str(m.MIN_FREE_MB))"],
                    cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"MINFREE={expected}", proc.stdout)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
