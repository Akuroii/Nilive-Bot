"""Backup verification/restore and Dashboard health/runtime regressions."""
import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-backup-restore-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "source.db")
os.environ["OWNER_ID"] = "999"
os.environ["SECRET_KEY"] = "test-only-secret-key-not-a-production-credential"

import aiosqlite
import database
import cogs.backup as backup_mod
from utils.backup_restore import restore_sqlite_database, verify_sqlite_database
from dashboard.app import app


class BackupRestoreTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(database.init_db())

    async def test_created_backup_is_verified_and_restores_to_temp_database(self):
        async with aiosqlite.connect(database.DB_PATH) as db:
            await db.execute("CREATE TABLE IF NOT EXISTS restore_probe(value TEXT)")
            await db.execute("DELETE FROM restore_probe")
            await db.execute("INSERT INTO restore_probe VALUES ('round-trip-✓')")
            await db.commit()
        backup_dir = os.path.join(_TMP.name, "backups")
        with patch.object(backup_mod, "DB_PATH", database.DB_PATH), \
             patch.object(backup_mod, "BACKUP_DIR", backup_dir), \
             patch.object(backup_mod, "SECONDARY_BACKUP_DIR", None):
            result = await backup_mod._do_backup()
        self.assertTrue(result["verified"])
        backup_path = os.path.join(backup_dir, result["filename"])
        self.assertTrue((await verify_sqlite_database(backup_path))["ok"])

        destination = os.path.join(_TMP.name, "restored", "nero.db")
        restored = await restore_sqlite_database(
            backup_path, destination, confirm_stopped=True)
        self.assertTrue(restored["ok"])
        with sqlite3.connect(destination) as db:
            self.assertEqual(db.execute("SELECT value FROM restore_probe").fetchone()[0], "round-trip-✓")

    async def test_restore_refuses_overwrite_and_unconfirmed_live_restore(self):
        source = os.path.join(_TMP.name, "source.db")
        destination = os.path.join(_TMP.name, "existing.db")
        Path(destination).write_bytes(Path(source).read_bytes())
        with self.assertRaises(FileExistsError):
            await restore_sqlite_database(source, destination, confirm_stopped=True)
        with self.assertRaises(RuntimeError):
            await restore_sqlite_database(source, destination, force=True, confirm_stopped=False)
        with self.assertRaises(ValueError):
            await restore_sqlite_database(source, source, force=True, confirm_stopped=True)

    async def test_corrupt_backup_fails_verification(self):
        corrupt = os.path.join(_TMP.name, "corrupt.db")
        Path(corrupt).write_bytes(b"not a sqlite database")
        with self.assertRaises(Exception):
            await verify_sqlite_database(corrupt)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
