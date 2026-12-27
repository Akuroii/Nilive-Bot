"""Thread destinations for the Embed Builder (channel picker + send path).

Covers:
- /api/guild/channels?threads=1 listing: active public/announcement/private
  (joined only), archived public, archived private-joined; locked/archived
  state fields; private threads the bot has not joined are excluded.
- Without ?threads=1 the listing is unchanged (no thread rows).
- Send resolution at send time: archived unlocked thread is explicitly
  unarchived then posted to; archived+locked without Manage Threads is a
  hard explicit error with NO message attempt and NO parent fallback;
  locked-thread 403 is reported as a locked-thread error; deleted/unknown
  destinations error explicitly; normal text channels are unchanged.

Discord HTTP is mocked at the module `_req` boundary (same pattern as the
footer-paths tests). No network, no live Discord.
"""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DASHBOARD_TESTING"] = "1"
os.environ.setdefault("OWNER_ID", "999999999")
os.environ["DISCORD_TOKEN"] = "test-token-not-real"

from scripts.phase1_support import GUILD, USER, reset_database, execute  # noqa: E402
import dashboard.app as dash  # noqa: E402
import dashboard.api.core as core_module  # noqa: E402
import dashboard.api.embedbuilder as eb_module  # noqa: E402
from dashboard.utils.discord_guild_cache import clear_cache  # noqa: E402


PARENT = "100"
PARENT2 = "101"
ACTIVE_PUBLIC = "201"
ACTIVE_ANNOUNCE = "202"
ACTIVE_PRIVATE_JOINED = "203"
ACTIVE_PRIVATE_NOT_JOINED = "204"
ACTIVE_LOCKED = "205"
ARCHIVED_PUBLIC = "206"
ARCHIVED_LOCKED = "207"
ARCHIVED_PRIVATE_JOINED = "208"
DELETED = "299"


class Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.headers = {}

    def json(self):
        return self._payload


def _thread(tid, name, ttype, parent, archived=False, locked=False):
    return {
        "id": tid, "name": name, "type": ttype, "parent_id": parent,
        "thread_metadata": {"archived": archived, "locked": locked,
                            "auto_archive_duration": 1440,
                            "archive_timestamp": "2026-01-01T00:00:00+00:00"},
    }


CHANNELS_PAYLOAD = [
    {"id": "900", "name": "Info", "type": 4, "position": 0},
    {"id": PARENT, "name": "general", "type": 0, "parent_id": "900", "position": 0},
    {"id": PARENT2, "name": "news", "type": 5, "parent_id": "900", "position": 1},
]

ACTIVE_THREADS = [
    _thread(ACTIVE_PUBLIC, "welcome-thread", 11, PARENT),
    _thread(ACTIVE_ANNOUNCE, "announce-thread", 10, PARENT2),
    _thread(ACTIVE_PRIVATE_JOINED, "secret-joined", 12, PARENT),
    _thread(ACTIVE_PRIVATE_NOT_JOINED, "secret-not-joined", 12, PARENT),
    _thread(ACTIVE_LOCKED, "locked-active", 11, PARENT, locked=True),
]
ARCHIVED_PUBLIC_BY_PARENT = {
    PARENT: [
        _thread(ARCHIVED_PUBLIC, "old-topic", 11, PARENT, archived=True),
        _thread(ARCHIVED_LOCKED, "old-locked", 11, PARENT, archived=True, locked=True),
    ],
    PARENT2: [],
}
ARCHIVED_PRIVATE_JOINED_BY_PARENT = {
    PARENT: [_thread(ARCHIVED_PRIVATE_JOINED, "old-secret", 12, PARENT, archived=True)],
    PARENT2: [],
}
JOINED_PRIVATE = {ACTIVE_PRIVATE_JOINED}


def make_core_get(calls):
    def _get(url, headers=None, timeout=None, **kw):
        calls.append(("GET", url, None))
        if url.endswith(f"/guilds/{GUILD}/channels"):
            return Resp(200, CHANNELS_PAYLOAD)
        if "/threads/active" in url:
            return Resp(200, {"threads": ACTIVE_THREADS, "has_more": False})
        if "/threads/archived/public" in url:
            for pid, rows in ARCHIVED_PUBLIC_BY_PARENT.items():
                if f"/channels/{pid}/" in url:
                    return Resp(200, {"threads": rows, "has_more": False})
            return Resp(200, {"threads": [], "has_more": False})
        if "/users/@me/threads/archived/private" in url:
            for pid, rows in ARCHIVED_PRIVATE_JOINED_BY_PARENT.items():
                if f"/channels/{pid}/" in url:
                    return Resp(200, {"threads": rows, "has_more": False})
            return Resp(200, {"threads": [], "has_more": False})
        if "/members/@me" in url:
            tid = url.rstrip("/").split("/channels/")[1].split("/")[0]
            return Resp(200, {}) if tid in JOINED_PRIVATE else Resp(404, {})
        return Resp(404, {})
    return _get


class _Req:
    """Namespace stand-in for the requests module in the API modules."""
    class _Exceptions:
        RequestException = Exception

    exceptions = _Exceptions()

    def __init__(self, get=None, post=None, patch=None):
        self.get = get
        self.post = post
        self.patch = patch


def make_send_reqs(calls, channel_meta, patch_status=200, post_status=201):
    """channel_meta: {channel_id: (status, payload) for GET /channels/{id}}."""
    def _get(url, headers=None, timeout=None, **kw):
        calls.append(("GET", url, None))
        cid = url.rstrip("/").split("/")[-1]
        if cid in channel_meta:
            status, payload = channel_meta[cid]
            return Resp(status, payload)
        return Resp(404, {})

    def _patch(url, headers=None, json=None, timeout=None, **kw):
        calls.append(("PATCH", url, json))
        return Resp(patch_status, {})

    def _post(url, headers=None, json=None, timeout=None, **kw):
        calls.append(("POST", url, json))
        return Resp(post_status, {"id": "555000111222333444", "channel_id": url.split("/")[6] if "/channels/" in url else None})

    return _Req(get=_get, post=_post, patch=_patch)


def _meta(tid, name, ttype, parent, archived=False, locked=False):
    return {"id": tid, "name": name, "type": ttype, "guild_id": str(GUILD),
            "parent_id": parent,
            "thread_metadata": {"archived": archived, "locked": locked}}


class ThreadListingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(reset_database())
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        dash.app.config.update(TESTING=True)

    def setUp(self):
        clear_cache()
        self.client = dash.app.test_client()
        with self.client.session_transaction() as session:
            session["user"] = {"id": str(USER), "username": "test"}
            session["guild_id"] = GUILD
            session["expires_at"] = 9999999999
            session["csrf_token"] = "test-csrf"

    def _channels(self, qs=""):
        calls = []
        with patch.object(core_module, "_req", _Req(get=make_core_get(calls))):
            resp = self.client.get(f"/api/guild/channels{qs}")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        return resp.get_json(), calls

    def test_threads_param_lists_every_supported_state(self):
        data, _calls = self._channels("?threads=1")
        by_id = {r["id"]: r for r in data["results"]}
        for tid in (ACTIVE_PUBLIC, ACTIVE_ANNOUNCE, ACTIVE_PRIVATE_JOINED,
                    ACTIVE_LOCKED, ARCHIVED_PUBLIC, ARCHIVED_LOCKED,
                    ARCHIVED_PRIVATE_JOINED, PARENT, PARENT2):
            self.assertIn(tid, by_id, tid)
        self.assertNotIn(ACTIVE_PRIVATE_NOT_JOINED, by_id,
                         "private thread the bot has not joined must not be offered")
        self.assertEqual(by_id[ACTIVE_PUBLIC]["raw_type"], 11)
        self.assertEqual(by_id[ACTIVE_ANNOUNCE]["raw_type"], 10)
        self.assertEqual(by_id[ACTIVE_PRIVATE_JOINED]["raw_type"], 12)
        self.assertTrue(by_id[ACTIVE_PUBLIC]["is_thread"])
        self.assertEqual(by_id[ACTIVE_PUBLIC]["thread_state"], "active")
        self.assertEqual(by_id[ARCHIVED_PUBLIC]["thread_state"], "archived")
        self.assertFalse(by_id[ARCHIVED_PUBLIC]["locked"])
        self.assertTrue(by_id[ARCHIVED_LOCKED]["locked"])
        self.assertTrue(by_id[ACTIVE_LOCKED]["locked"])
        self.assertEqual(by_id[ACTIVE_LOCKED]["thread_state"], "active")
        self.assertEqual(by_id[ARCHIVED_PUBLIC]["parent_id"], PARENT)
        self.assertEqual(by_id[PARENT].get("is_thread", False), False)

    def test_without_threads_param_listing_unchanged(self):
        data, _calls = self._channels("")
        ids = {r["id"] for r in data["results"]}
        self.assertIn(PARENT, ids)
        for tid in (ACTIVE_PUBLIC, ARCHIVED_PUBLIC, ARCHIVED_PRIVATE_JOINED):
            self.assertNotIn(tid, ids)


class ThreadSendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        asyncio.run(reset_database())
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        dash.app.config.update(TESTING=True)

    def setUp(self):
        clear_cache()
        self.client = dash.app.test_client()
        with self.client.session_transaction() as session:
            session["user"] = {"id": str(USER), "username": "test"}
            session["guild_id"] = GUILD
            session["expires_at"] = 9999999999
            session["csrf_token"] = "test-csrf"

    def _send(self, channel_id, meta, patch_status=200, post_status=201):
        calls = []
        reqs = make_send_reqs(calls, meta, patch_status=patch_status, post_status=post_status)
        with patch.object(eb_module, "_req", reqs):
            resp = self.client.post(
                "/api/embedbuilder/send",
                data={"channel_id": channel_id,
                      "payload_json": json.dumps({"content": "hello thread"})},
                headers={"X-CSRF-Token": "test-csrf"})
        return resp, calls

    def _posts(self, calls):
        return [c for c in calls if c[0] == "POST"]

    def _assert_no_parent_fallback(self, calls, parent=PARENT):
        for method, url, _j in calls:
            self.assertNotIn(f"/channels/{parent}/messages", url)
            self.assertNotIn(f"/channels/{parent}/attachments", url)

    def test_normal_text_channel_unchanged(self):
        meta = {PARENT: (200, {"id": PARENT, "name": "general", "type": 0, "guild_id": str(GUILD)})}
        resp, calls = self._send(PARENT, meta)
        data = resp.get_json()
        self.assertTrue(data["success"], data)
        self.assertEqual(data["destination_type"], "channel")
        self.assertEqual(len(self._posts(calls)), 1)
        self.assertFalse([c for c in calls if c[0] == "PATCH"])

    def test_active_public_thread_delivery(self):
        meta = {ACTIVE_PUBLIC: (200, _meta(ACTIVE_PUBLIC, "welcome-thread", 11, PARENT))}
        resp, calls = self._send(ACTIVE_PUBLIC, meta)
        data = resp.get_json()
        self.assertTrue(data["success"], data)
        self.assertEqual(data["destination_type"], "thread")
        self.assertFalse(data["thread_unarchived"])
        self.assertFalse([c for c in calls if c[0] == "PATCH"])
        self.assertIn(f"/channels/{ACTIVE_PUBLIC}/messages", self._posts(calls)[0][1])
        self._assert_no_parent_fallback(calls)

    def test_archived_unlocked_thread_is_unarchived_then_posted(self):
        meta = {ARCHIVED_PUBLIC: (200, _meta(ARCHIVED_PUBLIC, "old-topic", 11, PARENT, archived=True))}
        resp, calls = self._send(ARCHIVED_PUBLIC, meta)
        data = resp.get_json()
        self.assertTrue(data["success"], data)
        self.assertTrue(data["thread_unarchived"])
        patches = [c for c in calls if c[0] == "PATCH"]
        self.assertTrue(patches)
        self.assertEqual(patches[0][2], {"archived": False})
        # Unarchive strictly before the message POST, to the thread itself.
        kinds = [c[0] for c in calls]
        self.assertLess(kinds.index("PATCH"), kinds.index("POST"))
        self.assertIn(f"/channels/{ARCHIVED_PUBLIC}/messages", self._posts(calls)[0][1])
        self._assert_no_parent_fallback(calls)

    def test_archived_locked_thread_without_permission_fails_explicitly(self):
        meta = {ARCHIVED_LOCKED: (200, _meta(ARCHIVED_LOCKED, "old-locked", 11, PARENT,
                                             archived=True, locked=True))}
        resp, calls = self._send(ARCHIVED_LOCKED, meta, patch_status=403)
        data = resp.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(resp.status_code, 403)
        self.assertIn("locked", data["error"].lower())
        self.assertIn("Manage Threads", data["error"])
        self.assertEqual(self._posts(calls), [], "must never attempt the send")
        self._assert_no_parent_fallback(calls)

    def test_locked_active_thread_403_is_reported_as_locked(self):
        meta = {ACTIVE_LOCKED: (200, _meta(ACTIVE_LOCKED, "locked-active", 11, PARENT, locked=True))}
        resp, calls = self._send(ACTIVE_LOCKED, meta, post_status=403)
        data = resp.get_json()
        self.assertFalse(data["success"])
        self.assertIn("locked", data["error"].lower())
        self.assertIn("Manage Threads", data["error"])
        self._assert_no_parent_fallback(calls)

    def test_deleted_destination_errors_without_sending(self):
        resp, calls = self._send(DELETED, {})
        data = resp.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(resp.status_code, 404)
        self.assertIn("not found", data["error"].lower())
        self.assertEqual(self._posts(calls), [])
        self.assertFalse([c for c in calls if c[0] == "PATCH"])

    def test_private_thread_not_joined_is_not_found_at_resolution(self):
        # Discord returns 404 for a private thread the bot cannot access.
        resp, calls = self._send(ACTIVE_PRIVATE_NOT_JOINED, {})
        data = resp.get_json()
        self.assertFalse(data["success"])
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(self._posts(calls), [])

    def test_archived_unlocked_unarchive_refused_then_send_403_is_thread_error(self):
        meta = {ARCHIVED_PUBLIC: (200, _meta(ARCHIVED_PUBLIC, "old-topic", 11, PARENT, archived=True))}
        resp, calls = self._send(ARCHIVED_PUBLIC, meta, patch_status=403, post_status=403)
        data = resp.get_json()
        self.assertFalse(data["success"])
        self.assertIn("thread", data["error"].lower())
        self._assert_no_parent_fallback(calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
