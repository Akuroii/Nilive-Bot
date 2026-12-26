"""Dashboard /api/backups/trigger must not report success when the off-volume copy failed."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_TMP = tempfile.TemporaryDirectory(prefix="nilive-backup-dash-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP.name, "source.db")
os.environ["OWNER_ID"] = "999"
os.environ["SECRET_KEY"] = "test-only-secret-key-not-a-production-credential"

import cogs.backup as backup_mod  # noqa: E402
import dashboard.api.backups as api  # noqa: E402
from dashboard.app import app  # noqa: E402

# bypass the auth decorators (covered elsewhere); exercise the view body itself
_view = api.api_trigger_backup.__wrapped__.__wrapped__


class TriggerResponseTests(unittest.TestCase):
    def call(self, result=None, exc=None):
        async def fake():
            if exc:
                raise exc
            return result
        api._last_backup_trigger_at = 0.0
        with app.test_request_context("/api/backups/trigger", method="POST"), \
                patch.object(api, "get_session_guild_id", return_value="1"), \
                patch.object(api, "log_action"), \
                patch.object(backup_mod, "_do_backup", fake):
            resp = _view()
        resp, code = resp if isinstance(resp, tuple) else (resp, 200)
        return resp.get_json(), code

    def test_remote_failure_is_502_not_success_and_keeps_cooldown(self):
        body, code = self.call({"filename": "f.db", "size_bytes": 5, "remote_ok": False,
                                "remote": {"error": "EndpointConnectionError"}})
        self.assertEqual(code, 502)
        self.assertFalse(body["success"])
        self.assertTrue(body["local_ok"])
        self.assertIn("off-volume upload failed", body["error"])
        self.assertGreater(api._last_backup_trigger_at, 0, "local file was made; cooldown stays spent")

    def test_verified_remote_is_success(self):
        body, code = self.call({"filename": "f.db", "size_bytes": 5, "remote_ok": True})
        self.assertEqual(code, 200)
        self.assertTrue(body["success"] and body["off_volume"])

    def test_not_configured_is_success_without_off_volume(self):
        body, code = self.call({"filename": "f.db", "size_bytes": 5, "remote_ok": None})
        self.assertEqual(code, 200)
        self.assertFalse(body["off_volume"])

    def test_backup_error_is_500_and_releases_cooldown(self):
        body, code = self.call(exc=backup_mod.BackupInProgress("A backup is already running"))
        self.assertEqual(code, 500)
        self.assertFalse(body["success"])
        self.assertEqual(api._last_backup_trigger_at, 0.0)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        _TMP.cleanup()
