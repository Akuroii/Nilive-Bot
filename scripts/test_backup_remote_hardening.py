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
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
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
