"""PR #198 final-review regressions (Discord HTTP mocked at the `_req` seam).

D-A  Private ACTIVE threads past the membership-check cap must not be offered
     (the listing is documented fail-closed: unverified is never access).
D-B  A request that fails pure validation (oversize file) must not first
     unarchive / reconfigure the destination thread.
D-C  The send response must say whether the auto-archive extension actually
     succeeded, so the UI does not promise "7 days" it never confirmed.

Mocked HTTP only: this is NOT a live-Discord test.
"""
import asyncio
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location(
    "_eb_threads_harness", ROOT / "tests" / "test_embedbuilder_threads.py")
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)


def _login(testcase):
    H.clear_cache()
    testcase.client = H.dash.app.test_client()
    with testcase.client.session_transaction() as session:
        session["user"] = {"id": str(H.USER), "username": "test"}
        session["guild_id"] = H.GUILD
        session["expires_at"] = 9999999999
        session["csrf_token"] = "test-csrf"


def _setup_db():
    asyncio.run(H.reset_database())
    H.execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
              "VALUES (?,?,'owner',1)", (H.GUILD, H.USER))
    H.dash.app.config.update(TESTING=True)


class PrivateThreadCapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _setup_db()

    def setUp(self):
        _login(self)

    def _list(self, active, joined):
        calls = []
        empty = {H.PARENT: [], H.PARENT2: []}
        with patch.object(H, "ACTIVE_THREADS", active), \
                patch.object(H, "ARCHIVED_PUBLIC_BY_PARENT", empty), \
                patch.object(H, "ARCHIVED_PRIVATE_JOINED_BY_PARENT", empty), \
                patch.object(H, "JOINED_PRIVATE", joined), \
                patch.object(H.core_module, "_req", H._Req(get=H.make_core_get(calls))):
            resp = self.client.get("/api/guild/channels?threads=1")
        self.assertEqual(resp.status_code, 200)
        return resp.get_json()

    def test_joined_private_thread_within_cap_still_listed(self):
        active = [H._thread(str(5000 + i), f"p{i}", 12, H.PARENT) for i in range(5)]
        data = self._list(active, {"5002"})
        ids = {r["id"] for r in data["results"]}
        self.assertIn("5002", ids)
        self.assertEqual(ids & {"5000", "5001", "5003", "5004"}, set())
        self.assertNotIn("threads_truncated", data)

    def test_unverified_private_threads_beyond_cap_are_not_offered(self):
        active = [H._thread(str(5000 + i), f"p{i}", 12, H.PARENT) for i in range(130)]
        data = self._list(active, set())  # bot has joined none of them
        offered = [r["id"] for r in data["results"] if r["id"].startswith("5")
                   and r.get("is_thread")]
        self.assertEqual(offered, [], f"unverified private threads offered: {len(offered)}")
        self.assertTrue(data.get("threads_truncated"),
                        "skipping the check must be flagged, never silent")


class RateLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _setup_db()

    def setUp(self):
        _login(self)

    def test_scan_stops_at_first_429(self):
        calls = []
        base = H.make_core_get(calls)

        def get(url, headers=None, timeout=None, **kw):
            if "/threads/archived/" in url:
                calls.append(url)
                return H.Resp(429, {"retry_after": 5})
            return base(url, headers=headers, timeout=timeout, **kw)
        with patch.object(H.core_module, "_req", H._Req(get=get)):
            resp = self.client.get("/api/guild/channels?threads=1&refresh=1")
        data = resp.get_json()
        archived_calls = [c for c in calls if "/threads/archived/" in c]
        self.assertEqual(len(archived_calls), 1, archived_calls)
        self.assertTrue(data.get("threads_truncated"))


class ThreadMutationOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _setup_db()

    def setUp(self):
        _login(self)

    def _post(self, reqs, with_big_file=False):
        data = {"channel_id": H.ARCHIVED_PUBLIC,
                "payload_json": json.dumps({"content": "hello thread"})}
        if with_big_file:
            data["files"] = (io.BytesIO(b"0" * (21 * 1024 * 1024)), "big.bin")
        with patch.object(H.eb_module, "_req", reqs):
            return self.client.post(
                "/api/embedbuilder/send", data=data,
                content_type="multipart/form-data",
                headers={"X-CSRF-Token": "test-csrf"})

    def _meta(self):
        return {H.ARCHIVED_PUBLIC: (200, H._meta(H.ARCHIVED_PUBLIC, "old-topic", 11,
                                                 H.PARENT, archived=True))}

    def test_oversize_file_does_not_touch_archived_thread(self):
        calls = []
        resp = self._post(H.make_send_reqs(calls, self._meta()), with_big_file=True)
        self.assertEqual(resp.status_code, 400, resp.get_data(as_text=True))
        self.assertEqual([c for c in calls if c[0] == "PATCH"], [],
                         "thread was unarchived/reconfigured by a request that was rejected")
        self.assertEqual([c for c in calls if c[0] == "POST"], [])

    def test_auto_archive_extension_result_is_reported(self):
        for second_status, expected in ((200, True), (400, False)):
            with self.subTest(second_status=second_status):
                calls = []
                reqs = H.make_send_reqs(calls, self._meta())

                def _patch(url, headers=None, json=None, timeout=None,
                           _calls=calls, _s=second_status, **kw):
                    _calls.append(("PATCH", url, json))
                    status = 200 if json == {"archived": False} else _s
                    return H.Resp(status, {})
                reqs.patch = _patch
                resp = self._post(reqs)
                body = resp.get_json()
                self.assertTrue(body["success"], body)
                self.assertTrue(body["thread_unarchived"])
                self.assertIs(body.get("auto_archive_extended"), expected, body)

    def test_ui_does_not_promise_seven_days_unconditionally(self):
        html = (ROOT / "dashboard/templates/manage/embedbuilder.html").read_text(encoding="utf-8")
        i = html.index("archive again after 7 days without messages)'")
        window = html[max(0, i - 400):i]
        self.assertIn("auto_archive_extended", window)


class StatusTextContrastTests(unittest.TestCase):
    """Fill colours (--success/--warning) fail AA as small text in the light
    theme (4.32:1 / 3.25:1); status *text* must use the -text roles."""

    def test_pr_touched_status_text_uses_text_roles(self):
        health = (ROOT / "dashboard/templates/general/health.html").read_text(encoding="utf-8")
        self.assertNotIn("'var(--success)' if is_online", health)
        self.assertIn("var(--success-text)", health)
        eb = (ROOT / "dashboard/templates/manage/embedbuilder.html").read_text(encoding="utf-8")
        self.assertNotIn("el.style.color = ok ? 'var(--success)'", eb)
        self.assertIn("el.style.color = ok ? 'var(--success-text)'", eb)


class BoosterHelpTextMatchesPolicyTests(unittest.TestCase):
    """The PR reversed the old "removal is a permanent opt-out" rule (see the
    POLICY CHANGE notes in tests/test_boost_delivery.py); the dashboard help
    text must not keep promising the opposite."""

    def test_help_text_does_not_promise_no_restore(self):
        html = (ROOT / "dashboard/templates/config/boost.html").read_text(encoding="utf-8")
        self.assertNotIn("Nero won\u2019t restore it in the same boost session", html)
        self.assertIn("Nero restores it", html)


if __name__ == "__main__":
    unittest.main()
