"""PR #194 review follow-ups: stale-definition race (M-1) and strict targets.

F1 - record_activities() reads the mission definitions BEFORE it takes its
     write lock. An admin edit / delete that commits in between used to be
     ignored by the in-flight event:
       P1: target raised 1 -> 100 while an event held target=1 -> the mission
           completed at 1/100 and paid its reward.
       P2: mission deleted (no activity yet, so deletion was allowed) while an
           event held the old definition -> an orphan mission_progress row was
           written and the reward of a deleted mission was paid.
     The event is simulated deterministically: `get_definitions` is replaced by
     a snapshot taken BEFORE the admin action, which is exactly the state an
     in-flight event is in.

F2 - `_normalize_target` coerced True -> 1 and 2.9 -> 2. Targets must be
     genuine positive whole numbers on every path that reaches the engine:
     create_definition, update_definition and both dashboard routes.

Scratch DB only (DATABASE_PATH below).

    python -m pytest tests/test_mission_definition_race_and_target.py
"""
import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault(
    "DATABASE_PATH",
    os.path.join(tempfile.gettempdir(), "nilive-mission-race-target-scratch.db"))

import aiosqlite  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from flask import Flask, session as flask_session  # noqa: E402

import database  # noqa: E402
from utils import mission_engine as me  # noqa: E402
from utils.economy_safe import get_balance  # noqa: E402
from dashboard import auth as dash_auth  # noqa: E402
from dashboard import permissions as dash_perms  # noqa: E402
from dashboard.api import missions as api_missions  # noqa: E402

GUILD, USER, CHANNEL = 990001, 990002, 990003
ADMIN_ID = 990500
_db_ready = False


@pytest_asyncio.fixture(autouse=True)
async def scratch_db():
    global _db_ready
    if not _db_ready:
        await database.init_db()
        await me.ensure_tables()
        _db_ready = True
    async with aiosqlite.connect(me.DB_PATH) as db:
        for table in ("missions_definitions", "mission_progress",
                      "pending_rewards", "economy"):
            await db.execute(f"DELETE FROM {table} WHERE guild_id=?", (GUILD,))
        await db.commit()
    yield


class _Sink:
    async def send(self, *args, **kwargs):
        pass


class FakeBot:
    """Just enough bot for notices and coin grants."""

    def get_guild(self, guild_id):
        return SimpleNamespace(id=guild_id, get_member=lambda uid: _Sink(),
                               get_channel=lambda cid: _Sink())


async def _make(**kwargs):
    payload = dict(name="Chatter", mtype="messages", target=1,
                   reward_type="coins", reward_value="500", period="daily")
    payload.update(kwargs)
    return await me.create_definition(GUILD, **payload)


async def _progress_rows():
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT mission_id, progress, completed FROM mission_progress "
            "WHERE guild_id=? ORDER BY mission_id", (GUILD,))
        return await cur.fetchall()


async def _definition_rows():
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, target, reward_value FROM missions_definitions "
            "WHERE guild_id=? ORDER BY id", (GUILD,))
        return await cur.fetchall()


def _freeze_definitions(monkeypatch, snapshot):
    """Make record_activities() see `snapshot`, as an in-flight event does."""
    async def stale(*args, **kwargs):
        return copy.deepcopy(snapshot)
    monkeypatch.setattr(me, "get_definitions", stale)


async def _event():
    return await me.record_activities(
        FakeBot(), GUILD, USER, {"messages": 1}, channel_id=CHANNEL)


# ═══════════════════════════════════════════════════════════════════════
# F1 - stale definition inside an in-flight event
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_p1_raised_target_is_honoured_by_an_in_flight_event(monkeypatch):
    mission_id = await _make(target=1)
    snapshot = await me.get_definitions(GUILD, enabled_only=True)   # event read this
    edited = await me.update_definition(GUILD, mission_id, {"target": 100})
    assert edited["ok"]                          # no activity yet, so allowed
    _freeze_definitions(monkeypatch, snapshot)

    completed = await _event()

    assert completed == []                       # 1/100 must NOT complete
    assert await _progress_rows() == [(mission_id, 1, 0)]
    assert await get_balance(GUILD, USER) == 0   # and nothing was paid


@pytest.mark.asyncio
async def test_p1_mission_still_completes_at_the_new_target(monkeypatch):
    """The fix must not break the normal path: completion happens, once, when
    progress reaches the CURRENT target."""
    mission_id = await _make(target=1)
    snapshot = await me.get_definitions(GUILD, enabled_only=True)
    await me.update_definition(GUILD, mission_id, {"target": 3})
    _freeze_definitions(monkeypatch, snapshot)

    assert await _event() == []                  # 1/3
    assert await _event() == []                  # 2/3
    done = await _event()                        # 3/3
    assert [d["id"] for d in done] == [mission_id]
    assert done[0]["target"] == 3                # callers see the live target
    assert await get_balance(GUILD, USER) == 500
    assert await _progress_rows() == [(mission_id, 3, 1)]


@pytest.mark.asyncio
async def test_edited_reward_is_paid_not_the_stale_one(monkeypatch):
    mission_id = await _make(target=1, reward_value="500")
    snapshot = await me.get_definitions(GUILD, enabled_only=True)
    await me.update_definition(GUILD, mission_id, {"reward_value": "700"})
    _freeze_definitions(monkeypatch, snapshot)

    done = await _event()

    assert [d["id"] for d in done] == [mission_id]
    assert await get_balance(GUILD, USER) == 700


@pytest.mark.asyncio
async def test_p2_deleted_mission_records_nothing_and_pays_nothing(monkeypatch):
    mission_id = await _make(target=1)
    snapshot = await me.get_definitions(GUILD, enabled_only=True)
    deleted = await me.delete_definition_checked(GUILD, mission_id)
    assert deleted["ok"]                         # no activity yet, so allowed
    _freeze_definitions(monkeypatch, snapshot)

    completed = await _event()

    assert completed == []
    assert await _definition_rows() == []
    assert await _progress_rows() == []          # no orphan progress row
    assert await get_balance(GUILD, USER) == 0   # no reward for a deleted mission


@pytest.mark.asyncio
async def test_disabled_mission_is_skipped_by_an_in_flight_event(monkeypatch):
    mission_id = await _make(target=1)
    snapshot = await me.get_definitions(GUILD, enabled_only=True)
    assert await me.set_definition_enabled(GUILD, mission_id, False)
    _freeze_definitions(monkeypatch, snapshot)

    assert await _event() == []
    assert await _progress_rows() == []
    assert await get_balance(GUILD, USER) == 0


@pytest.mark.asyncio
async def test_other_missions_in_the_same_event_still_progress(monkeypatch):
    """A skipped (deleted) mission must not strand its siblings."""
    gone = await _make(name="Gone", target=1)
    kept = await _make(name="Kept", target=1, reward_value="40")
    snapshot = await me.get_definitions(GUILD, enabled_only=True)
    assert (await me.delete_definition_checked(GUILD, gone))["ok"]
    _freeze_definitions(monkeypatch, snapshot)

    done = await _event()

    assert [d["id"] for d in done] == [kept]
    assert await _progress_rows() == [(kept, 1, 1)]
    assert await get_balance(GUILD, USER) == 40


# ═══════════════════════════════════════════════════════════════════════
# F2 - strict whole-number targets
# ═══════════════════════════════════════════════════════════════════════
VALID_TARGETS = [(1, 1), (5, 5), (50, 50), (10_000, 10_000),
                 ("7", 7), (" 12 ", 12), ("+3", 3), (50.0, 50)]
REJECTED = [
    (True, "whole number"), (False, "whole number"),
    (2.9, "whole number"), (0.5, "whole number"),
    (float("nan"), "whole number"), (float("inf"), "whole number"),
    (0, "positive"), (-1, "positive"), ("0", "positive"), ("-4", "positive"),
    (0.0, "positive"), (-3.0, "positive"),
    ("2.9", "number"), ("abc", "number"), ("", "number"), ("1_000", "number"),
    (None, "number"), ([5], "number"), ({"n": 5}, "number"),
]


@pytest.mark.parametrize("raw, expected", VALID_TARGETS)
def test_valid_targets_are_preserved(raw, expected):
    result = me._normalize_target(raw)
    assert result == expected and type(result) is int


@pytest.mark.parametrize("raw, fragment", REJECTED)
def test_invalid_targets_raise_a_safe_validation_error(raw, fragment):
    with pytest.raises(ValueError) as excinfo:
        me._normalize_target(raw)
    assert fragment in str(excinfo.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [True, 2.9, 0, -1, "2.9", "abc", None])
async def test_create_definition_rejects_bad_targets_and_writes_nothing(raw):
    with pytest.raises(ValueError):
        await _make(target=raw)
    assert await _definition_rows() == []


@pytest.mark.asyncio
async def test_create_definition_accepts_a_valid_integer_target():
    mission_id = await _make(target=25)
    assert await _definition_rows() == [(mission_id, 25, "500")]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [True, 2.9, 0, -1, "2.9", "abc", None])
async def test_update_definition_rejects_bad_targets_and_keeps_the_old_one(raw):
    mission_id = await _make(target=9)
    with pytest.raises(ValueError):
        await me.update_definition(GUILD, mission_id, {"target": raw})
    assert await _definition_rows() == [(mission_id, 9, "500")]


@pytest.mark.asyncio
async def test_update_definition_accepts_a_valid_integer_target():
    mission_id = await _make(target=9)
    result = await me.update_definition(GUILD, mission_id, {"target": 12})
    assert result["ok"]
    assert await _definition_rows() == [(mission_id, 12, "500")]


# --- the real dashboard routes (same harness shape as
#     tests/test_dashboard_api_security.py) -------------------------------
@pytest.fixture
def app():
    application = Flask(__name__)
    application.secret_key = "test-secret-key-for-session-only"
    return application


@pytest.fixture
def as_admin(monkeypatch):
    monkeypatch.setattr(dash_auth, "is_session_valid", lambda: True)
    monkeypatch.setattr(dash_auth, "refresh_session_if_needed", lambda: None)

    async def _level(guild_id, user_id):
        return "admin"

    monkeypatch.setattr(dash_perms, "_get_permission_level", _level)
    monkeypatch.setattr(api_missions, "log_action", lambda *a, **k: None)


def _call(app, fn, *args, body=None):
    with app.test_request_context(
            "/", method="POST", data=json.dumps(body),
            content_type="application/json"):
        flask_session["user"] = {"id": ADMIN_ID, "username": "admin"}
        flask_session["guild_id"] = GUILD
        result = fn(*args)
    return (result[0], result[1]) if isinstance(result, tuple) else (result, 200)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [True, 2.9, 0, -5, "2.9", "abc"])
async def test_dashboard_create_route_rejects_bad_targets(app, as_admin, raw):
    response, status = _call(
        app, api_missions.add_mission_definition_api,
        body={"name": "API", "type": "messages", "target": raw,
              "period": "daily", "reward_type": "coins",
              "reward_value": "10"})
    assert status == 400 and response.get_json()["success"] is False
    assert await _definition_rows() == []


@pytest.mark.asyncio
async def test_dashboard_create_route_accepts_an_integer_target(app, as_admin):
    response, status = _call(
        app, api_missions.add_mission_definition_api,
        body={"name": "API", "type": "messages", "target": 30,
              "period": "daily", "reward_type": "coins",
              "reward_value": "10"})
    assert status == 200 and response.get_json()["success"] is True
    assert [r[1] for r in await _definition_rows()] == [30]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [True, 2.9, 0, -5, "2.9"])
async def test_dashboard_edit_route_rejects_bad_targets(app, as_admin, raw):
    mission_id = await _make(target=9)
    response, status = _call(
        app, api_missions.update_mission_definition_api, mission_id,
        body={"target": raw})
    assert status == 400 and response.get_json()["success"] is False
    assert await _definition_rows() == [(mission_id, 9, "500")]


@pytest.mark.asyncio
async def test_dashboard_edit_route_accepts_an_integer_target(app, as_admin):
    mission_id = await _make(target=9)
    response, status = _call(
        app, api_missions.update_mission_definition_api, mission_id,
        body={"target": 14})
    assert status == 200 and response.get_json()["success"] is True
    assert await _definition_rows() == [(mission_id, 14, "500")]
