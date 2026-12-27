"""Thread destinations for the Embed Builder (channel picker + send path).

Covers (official Discord API contracts):
- /api/guild/channels?threads=1 listing: List Active Threads is
  UNPAGINATED (single call, no limit/since/has_more); archived public
  pages via before=<archive_timestamp>, joined-private archived pages via
  before=<thread id>; private-thread membership uses
  GET /channels/{id}/thread-members/@me (the /members/@me route must
  never be called) and fails closed; locked/archived state fields;
  threads_truncated is flagged instead of silently truncating.
- Without ?threads=1 the listing is unchanged (no thread rows).
- /api/guild/channels/resolve: server-side resolution of one snowflake ID
  (bot token) — guild/type/membership verified before a row is returned.
- Send resolution at send time: archived unlocked thread is explicitly
  unarchived then posted to; archived+locked without Manage Threads is a
  hard explicit error with NO message attempt and NO parent fallback;
  locked-thread 403 is reported as a locked-thread error; deleted/unknown
  destinations error explicitly; voice/stage/category/forum/media parents
  are rejected server-side; normal text channels are unchanged.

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


def _thread(tid, name, ttype, parent, archived=False, locked=False, ts=None):
    return {
        "id": tid, "name": name, "type": ttype, "parent_id": parent,
        "thread_metadata": {"archived": archived, "locked": locked,
                            "auto_archive_duration": 1440,
                            "archive_timestamp": ts or "2026-01-01T00:00:00+00:00"},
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


WRONG_MEMBERSHIP_CALLS = []


def _expected_cursor(prev_threads, kind):
    if kind == "public":
        stamps = [(t.get("thread_metadata") or {}).get("archive_timestamp") for t in prev_threads]
        stamps = [s for s in stamps if isinstance(s, str) and s]
        return min(stamps) if stamps else None
    ids = [int(t["id"]) for t in prev_threads if str(t.get("id") or "").isdigit()]
    return str(min(ids)) if ids else None


def make_core_get(calls, archived_pages=None, channels_payload=None):
    """Mock Discord GETs for the listing.

    archived_pages: {(parent_id, "public"|"private"): [(threads, has_more), ...]}
    Pages are served in order; a follow-up request whose `before` cursor
    does not match the previous page's cursor gets an empty page, so the
    pagination tests fail if the code walks cursors incorrectly.
    """
    page_counts = {}

    def _archived(url, pid, kind, default_rows):
        key = (pid, kind)
        if archived_pages and key in archived_pages:
            pages = archived_pages[key]
            idx = page_counts.get(key, 0)
            page_counts[key] = idx + 1
            if idx > 0:
                before = None
                for part in url.split("?", 1)[-1].split("&"):
                    if part.startswith("before="):
                        before = part[len("before="):]
                expected = _expected_cursor(pages[idx - 1][0], kind)
                if before != expected:
                    return Resp(200, {"threads": [], "has_more": False})
            threads, has_more = pages[min(idx, len(pages) - 1)]
            return Resp(200, {"threads": threads, "has_more": has_more})
        return Resp(200, {"threads": default_rows, "has_more": False})

    def _get(url, headers=None, timeout=None, **kw):
        calls.append(("GET", url, None))
        if url.endswith(f"/guilds/{GUILD}/channels"):
            return Resp(200, channels_payload if channels_payload is not None else CHANNELS_PAYLOAD)
        if "/threads/active" in url:
            return Resp(200, {"threads": ACTIVE_THREADS, "has_more": False})
        if "/threads/archived/public" in url:
            for pid, rows in ARCHIVED_PUBLIC_BY_PARENT.items():
                if f"/channels/{pid}/" in url:
                    return _archived(url, pid, "public", rows)
            return Resp(200, {"threads": [], "has_more": False})
        if "/users/@me/threads/archived/private" in url:
            for pid, rows in ARCHIVED_PRIVATE_JOINED_BY_PARENT.items():
                if f"/channels/{pid}/" in url:
                    return _archived(url, pid, "private", rows)
            return Resp(200, {"threads": [], "has_more": False})
        if "/thread-members/@me" in url:
            tid = url.rstrip("/").split("/channels/")[1].split("/")[0]
            return Resp(200, {}) if tid in JOINED_PRIVATE else Resp(404, {})
        if "/members/@me" in url:
            # The wrong route must never be used for thread membership.
            WRONG_MEMBERSHIP_CALLS.append(url)
            return Resp(404, {})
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

    def _channels(self, qs="", **mock_kw):
        calls = []
        with patch.object(core_module, "_req", _Req(get=make_core_get(calls, **mock_kw))):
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

    def test_active_threads_fetched_once_without_pagination_params(self):
        # GET /guilds/{id}/threads/active takes NO limit/since/before and
        # returns no has_more — exactly one call, bare URL.
        _data, calls = self._channels("?threads=1")
        active = [u for _m, u, _j in calls if "/threads/active" in u]
        self.assertEqual(len(active), 1, active)
        self.assertNotIn("?", active[0], active[0])
        self.assertNotIn("limit=", active[0])
        self.assertNotIn("since=", active[0])

    def test_membership_uses_thread_members_route_only(self):
        WRONG_MEMBERSHIP_CALLS.clear()
        _data, calls = self._channels("?threads=1")
        self.assertEqual(WRONG_MEMBERSHIP_CALLS, [],
                         f"wrong membership route called: {WRONG_MEMBERSHIP_CALLS}")
        for _m, url, _j in calls:
            if "/members/@me" in url:
                self.assertIn("/thread-members/@me", url, url)
        checked = [u for _m, u, _j in calls if "/thread-members/@me" in u]
        self.assertTrue(any(f"/channels/{ACTIVE_PRIVATE_JOINED}/" in u for u in checked), checked)
        self.assertTrue(any(f"/channels/{ACTIVE_PRIVATE_NOT_JOINED}/" in u for u in checked), checked)

    def test_archived_public_paginates_with_before_timestamp(self):
        page1 = [_thread("301", "p1-a", 11, PARENT, archived=True, ts="2026-01-03T00:00:00+00:00"),
                 _thread("302", "p1-b", 11, PARENT, archived=True, ts="2026-01-02T00:00:00+00:00")]
        page2 = [_thread("303", "p2-a", 11, PARENT, archived=True, ts="2026-01-01T00:00:00+00:00")]
        data, calls = self._channels(
            "?threads=1",
            archived_pages={(PARENT, "public"): [(page1, True), (page2, False)]})
        by_id = {r["id"]: r for r in data["results"]}
        for tid in ("301", "302", "303"):
            self.assertIn(tid, by_id, tid)
        befores = [u for _m, u, _j in calls
                   if f"/channels/{PARENT}/threads/archived/public" in u and "before=" in u]
        self.assertTrue(any("before=2026-01-02T00:00:00+00:00" in u for u in befores), befores)
        self.assertNotIn("threads_truncated", data)

    def test_archived_private_paginates_with_before_id(self):
        page1 = [_thread("401", "s1-a", 12, PARENT, archived=True),
                 _thread("402", "s1-b", 12, PARENT, archived=True)]
        page2 = [_thread("403", "s2-a", 12, PARENT, archived=True)]
        data, calls = self._channels(
            "?threads=1",
            archived_pages={(PARENT, "private"): [(page1, True), (page2, False)]})
        by_id = {r["id"]: r for r in data["results"]}
        for tid in ("401", "402", "403"):
            self.assertIn(tid, by_id, tid)
        befores = [u for _m, u, _j in calls
                   if f"/channels/{PARENT}/users/@me/threads/archived/private" in u and "before=" in u]
        self.assertTrue(any("before=401" in u for u in befores), befores)

    def test_threads_truncated_flagged_when_parent_cap_exceeded(self):
        many = [{"id": "900", "name": "Info", "type": 4, "position": 0}]
        many += [{"id": str(1000 + i), "name": f"ch{i}", "type": 0,
                  "parent_id": "900", "position": i} for i in range(51)]
        data, _calls = self._channels("?threads=1", channels_payload=many)
        self.assertTrue(data.get("threads_truncated"),
                        "cap hit must be explicit, never a silent first-N list")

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

    def test_voice_stage_category_forum_destinations_rejected_server_side(self):
        # A crafted/hand-edited destination must be rejected by the server
        # even though the picker never offers these types for sending.
        cases = [
            ("400", 2, "voice"), ("401", 13, "stage"),
            ("402", 4, "category"), ("403", 15, "forum"),
            ("404", 16, "media"),
        ]
        for cid, raw_type, label in cases:
            meta = {cid: (200, {"id": cid, "name": f"x{cid}", "type": raw_type,
                                "guild_id": str(GUILD)})}
            resp, calls = self._send(cid, meta)
            data = resp.get_json()
            self.assertFalse(data["success"], (cid, data))
            self.assertEqual(resp.status_code, 400, (cid, data))
            self.assertIn(label, data["error"].lower())
            self.assertEqual(self._posts(calls), [], cid)
            self.assertFalse([c for c in calls if c[0] == "PATCH"], cid)

    def test_typeless_channel_meta_still_sends(self):
        # Regression: _resolve_destination tolerates payloads without a
        # type field (raw_type=None) as ordinary channels — the send-type
        # gate must only reject positively-identified unsupported types,
        # or the cloud-uploads send path breaks wholesale.
        meta = {PARENT: (200, {"id": PARENT, "name": "general", "guild_id": str(GUILD)})}
        resp, calls = self._send(PARENT, meta)
        data = resp.get_json()
        self.assertTrue(data["success"], data)
        self.assertEqual(len(self._posts(calls)), 1)

    def test_news_channel_send_unchanged(self):
        meta = {PARENT2: (200, {"id": PARENT2, "name": "news", "type": 5, "guild_id": str(GUILD)})}
        resp, calls = self._send(PARENT2, meta)
        data = resp.get_json()
        self.assertTrue(data["success"], data)
        self.assertEqual(data["destination_type"], "channel")
        self.assertEqual(len(self._posts(calls)), 1)
        self._assert_no_parent_fallback(calls)

    def test_archived_unlocked_unarchive_refused_then_send_403_is_thread_error(self):
        meta = {ARCHIVED_PUBLIC: (200, _meta(ARCHIVED_PUBLIC, "old-topic", 11, PARENT, archived=True))}
        resp, calls = self._send(ARCHIVED_PUBLIC, meta, patch_status=403, post_status=403)
        data = resp.get_json()
        self.assertFalse(data["success"])
        self.assertIn("thread", data["error"].lower())
        self._assert_no_parent_fallback(calls)


RESOLVE_TEXT = "206000000000000001"
RESOLVE_THREAD = "206000000000000002"
RESOLVE_THREAD_DUP2 = "206000000000000003"
RESOLVE_PRIVATE_JOINED = "206000000000000004"
RESOLVE_PRIVATE_NOT = "206000000000000005"
RESOLVE_VOICE = "206000000000000006"
RESOLVE_FORUM = "206000000000000007"
RESOLVE_CROSS_GUILD = "206000000000000008"
RESOLVE_DELETED = "206000000000000099"


class ResolveEndpointTests(unittest.TestCase):
    """GET /api/guild/channels/resolve?id=… — server-verified row or explicit error."""

    @classmethod
    def setUpClass(cls):
        asyncio.run(reset_database())
        execute("INSERT OR REPLACE INTO dashboard_users (guild_id,user_id,permission_level,enabled) "
                "VALUES (?,?,'owner',1)", (GUILD, USER))
        dash.app.config.update(TESTING=True)

    def setUp(self):
        clear_cache()
        WRONG_MEMBERSHIP_CALLS.clear()
        self.client = dash.app.test_client()
        with self.client.session_transaction() as session:
            session["user"] = {"id": str(USER), "username": "test"}
            session["guild_id"] = GUILD
            session["expires_at"] = 9999999999
            session["csrf_token"] = "test-csrf"

    def _resolve(self, raw_id):
        objects = {
            RESOLVE_TEXT: (200, {"id": RESOLVE_TEXT, "name": "rules", "type": 0,
                                 "guild_id": str(GUILD), "parent_id": "900", "position": 3}),
            RESOLVE_THREAD: (200, _meta(RESOLVE_THREAD, "topic", 11, RESOLVE_TEXT, archived=True)),
            RESOLVE_THREAD_DUP2: (200, _meta(RESOLVE_THREAD_DUP2, "topic", 11, PARENT, archived=True)),
            RESOLVE_PRIVATE_JOINED: (200, _meta(RESOLVE_PRIVATE_JOINED, "secret-in", 12, RESOLVE_TEXT)),
            RESOLVE_PRIVATE_NOT: (200, _meta(RESOLVE_PRIVATE_NOT, "secret-out", 12, RESOLVE_TEXT)),
            RESOLVE_VOICE: (200, {"id": RESOLVE_VOICE, "name": "Lounge", "type": 2,
                                  "guild_id": str(GUILD)}),
            RESOLVE_FORUM: (200, {"id": RESOLVE_FORUM, "name": "showcase", "type": 15,
                                  "guild_id": str(GUILD)}),
            RESOLVE_CROSS_GUILD: (200, _meta(RESOLVE_CROSS_GUILD, "elsewhere", 11, RESOLVE_TEXT)),
        }
        objects[RESOLVE_CROSS_GUILD][1]["guild_id"] = "111111111111111111"
        joined = {RESOLVE_PRIVATE_JOINED}
        calls = []

        def _get(url, headers=None, timeout=None, **kw):
            calls.append(("GET", url, None))
            if url.endswith(f"/guilds/{GUILD}/channels"):
                return Resp(200, CHANNELS_PAYLOAD + [
                    {"id": RESOLVE_TEXT, "name": "rules", "type": 0,
                     "parent_id": "900", "position": 3}])
            if "/thread-members/@me" in url:
                tid = url.rstrip("/").split("/channels/")[1].split("/")[0]
                return Resp(200, {}) if tid in joined else Resp(404, {})
            if "/members/@me" in url:
                WRONG_MEMBERSHIP_CALLS.append(url)
                return Resp(404, {})
            cid = url.rstrip("/").split("/")[-1].split("?")[0]
            if cid in objects:
                status, payload = objects[cid]
                return Resp(status, payload)
            return Resp(404, {})

        with patch.object(core_module, "_req", _Req(get=_get)):
            resp = self.client.get(f"/api/guild/channels/resolve?id={raw_id}")
        self.assertEqual(WRONG_MEMBERSHIP_CALLS, [])
        return resp, calls

    def test_resolve_thread_outside_listing_returns_verified_row(self):
        resp, _calls = self._resolve(RESOLVE_THREAD)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertTrue(data["success"])
        row = data["result"]
        self.assertEqual(row["id"], RESOLVE_THREAD)
        self.assertTrue(row["is_thread"])
        self.assertEqual(row["raw_type"], 11)
        self.assertEqual(row["thread_state"], "archived")
        # Parent "rules" resolves from the guild channel list → context for duplicates.
        self.assertEqual(row["parent_id"], RESOLVE_TEXT)
        self.assertEqual(row["parent_name"], "rules")

    def test_resolve_duplicate_names_stay_distinguishable(self):
        resp1, _ = self._resolve(RESOLVE_THREAD)
        resp2, _ = self._resolve(RESOLVE_THREAD_DUP2)
        row1, row2 = resp1.get_json()["result"], resp2.get_json()["result"]
        self.assertEqual(row1["name"], row2["name"])
        self.assertNotEqual(row1["id"], row2["id"])
        self.assertNotEqual(row1["parent_name"], row2["parent_name"])

    def test_resolve_text_channel(self):
        resp, _calls = self._resolve(RESOLVE_TEXT)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertEqual(data["result"]["type"], "text")
        self.assertFalse(data["result"]["is_thread"])

    def test_resolve_malformed_id(self):
        for raw in ("abc", "123", "", RESOLVE_TEXT + "99999"):
            resp, _calls = self._resolve(raw)
            self.assertEqual(resp.status_code, 400, (raw, resp.get_json()))
            self.assertFalse(resp.get_json()["success"])

    def test_resolve_unknown_or_deleted(self):
        resp, _calls = self._resolve(RESOLVE_DELETED)
        self.assertEqual(resp.status_code, 404)
        self.assertIn("no channel or thread", resp.get_json()["error"].lower())

    def test_resolve_cross_guild_rejected(self):
        resp, _calls = self._resolve(RESOLVE_CROSS_GUILD)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 403, data)
        self.assertIn("different server", data["error"].lower())

    def test_resolve_unsupported_types_rejected(self):
        resp, _calls = self._resolve(RESOLVE_VOICE)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("voice", resp.get_json()["error"].lower())
        resp, _calls = self._resolve(RESOLVE_FORUM)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("forum", resp.get_json()["error"].lower())

    def test_resolve_private_thread_requires_membership(self):
        resp, _calls = self._resolve(RESOLVE_PRIVATE_NOT)
        data = resp.get_json()
        self.assertEqual(resp.status_code, 403, data)
        self.assertIn("has not joined", data["error"].lower())
        resp, _calls = self._resolve(RESOLVE_PRIVATE_JOINED)
        self.assertEqual(resp.status_code, 200, resp.get_json())
        self.assertTrue(resp.get_json()["success"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
