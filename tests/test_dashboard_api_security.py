"""Dashboard API security for the Mission and Trade surfaces.

What this pins down (all against the REAL route functions, so the real
permission decorator and the real guild-scoped engine queries run):

  * authentication: no session -> 401, never a partial action
  * authorization: a below-admin level -> 403, never a partial action
  * guild isolation / IDOR: a mission id from another guild cannot be
    deleted or toggled, and the request is answered with 404 rather than
    silently succeeding
  * mass assignment: a body that names another guild (or an id) cannot
    move the write out of the session's guild
  * input validation: the server rejects bad type/period/target/name/
    reward values with 400 and writes nothing (the dashboard's client-side
    checks are never the only gate)
  * read isolation: /api/trade/history only ever returns the session
    guild's rows, including when asked for another guild's member
  * malformed query strings: ?user_id=abc is 400, not a 500

Scratch DB only (DATABASE_PATH below); nothing here touches a real one.
CSRF is enforced for unsafe methods by dashboard/api/__init__.py's shared
before_request hook, which these direct route calls deliberately bypass so
the permission/guild checks can be tested in isolation.

    python -m pytest tests/test_dashboard_api_security.py
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("OWNER_ID", "704453350384730237")
os.environ.setdefault(
    "DATABASE_PATH",
    os.path.join(tempfile.gettempdir(), "nilive-dashboard-api-security.db")
)

import aiosqlite  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from flask import Flask, session as flask_session  # noqa: E402

import database  # noqa: E402
from utils import mission_engine as me  # noqa: E402
from utils import trade_engine  # noqa: E402
from dashboard import auth as dash_auth  # noqa: E402
from dashboard import permissions as dash_perms  # noqa: E402
from dashboard.api import missions as api_missions  # noqa: E402
from dashboard.api import trade as api_trade  # noqa: E402

GUILD_A, GUILD_B = 880001, 880002
ADMIN_ID = 880500
OTHER_USER = 880600
_db_ready = False


@pytest_asyncio.fixture(autouse=True)
async def scratch_db():
    global _db_ready
    if not _db_ready:
        await database.init_db()
        await me.ensure_tables()
        await trade_engine.ensure_trade_table()
        _db_ready = True
    async with aiosqlite.connect(me.DB_PATH) as db:
        await db.execute("DELETE FROM missions_definitions WHERE guild_id IN (?, ?)",
                         (GUILD_A, GUILD_B))
        await db.execute("DELETE FROM mission_progress WHERE guild_id IN (?, ?)",
                         (GUILD_A, GUILD_B))
        await db.execute("DELETE FROM pending_rewards WHERE guild_id IN (?, ?)",
                         (GUILD_A, GUILD_B))
        await db.execute("DELETE FROM trade_history WHERE guild_id IN (?, ?)",
                         (GUILD_A, GUILD_B))
        await db.commit()
    yield


@pytest.fixture
def app():
    application = Flask(__name__)
    application.secret_key = "test-secret-key-for-session-only"
    return application


@pytest.fixture
def grant(monkeypatch):
    """Control the permission decorator's view of the session."""
    def _grant(*, level="admin", authenticated=True):
        monkeypatch.setattr(dash_auth, "is_session_valid", lambda: authenticated)
        monkeypatch.setattr(dash_auth, "refresh_session_if_needed", lambda: None)

        async def _level(guild_id, user_id):
            return level

        monkeypatch.setattr(dash_perms, "_get_permission_level", _level)
    # The audit log is not under test here; keep it out of the DB.
    monkeypatch.setattr(api_missions, "log_action",
                        lambda *a, **k: None)
    return _grant


def _call(app, fn, *args, method="POST", guild=GUILD_A, body=None, query=""):
    """Run one decorated route inside a request context and normalise the
    (response, status) shape."""
    payload = json.dumps(body) if body is not None else None
    kwargs = {"method": method, "query_string": query}
    if payload is not None:
        kwargs["data"] = payload
        kwargs["content_type"] = "application/json"
    with app.test_request_context("/", **kwargs):
        flask_session["user"] = {"id": ADMIN_ID, "username": "admin"}
        flask_session["guild_id"] = guild
        result = fn(*args)
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, 200


async def _definition(guild_id, **kwargs):
    payload = dict(name="Mission", mtype="messages", target=5,
                   reward_type="coins", reward_value="100", period="daily")
    payload.update(kwargs)
    return await me.create_definition(guild_id, **payload)


async def _definition_row(mission_id):
    async with aiosqlite.connect(me.DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM missions_definitions WHERE id=?", (mission_id,))
        return await cur.fetchone()


async def _definition_count(guild_id):
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM missions_definitions WHERE guild_id=?",
            (guild_id,))
        return (await cur.fetchone())[0]


# ═══════════════════════════════════════════════════════════════════════
# 1. Authentication and authorization (fail closed, no partial action)
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_delete_requires_authentication(app, grant):
    grant(authenticated=False)
    mission_id = await _definition(GUILD_A)

    response, status = _call(
        app, api_missions.delete_mission_definition_api, mission_id,
        method="DELETE")

    assert status == 401
    assert response.get_json()["success"] is False
    assert await _definition_row(mission_id) is not None


@pytest.mark.asyncio
async def test_delete_requires_admin_level(app, grant):
    grant(level="moderator")
    mission_id = await _definition(GUILD_A)

    response, status = _call(
        app, api_missions.delete_mission_definition_api, mission_id,
        method="DELETE")

    assert status == 403
    assert await _definition_row(mission_id) is not None


@pytest.mark.asyncio
async def test_trade_history_requires_authentication(app, grant):
    grant(authenticated=False)
    response, status = _call(
        app, api_trade.api_trade_history, method="GET")
    assert status == 401
    assert response.get_json()["success"] is False


@pytest.mark.asyncio
async def test_trade_history_requires_admin_level(app, grant):
    grant(level="moderator")
    response, status = _call(app, api_trade.api_trade_history, method="GET")
    assert status == 403


# ═══════════════════════════════════════════════════════════════════════
# 2. Guild isolation / IDOR (object id from another guild)
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_delete_cannot_touch_another_guilds_mission(app, grant):
    grant()
    foreign = await _definition(GUILD_B, name="Foreign")

    response, status = _call(
        app, api_missions.delete_mission_definition_api, foreign,
        method="DELETE", guild=GUILD_A)

    assert status == 404
    assert response.get_json()["success"] is False
    row = await _definition_row(foreign)
    assert row is not None and row["guild_id"] == GUILD_B


@pytest.mark.asyncio
async def test_toggle_cannot_touch_another_guilds_mission(app, grant):
    grant()
    foreign = await _definition(GUILD_B, name="Foreign toggle")

    response, status = _call(
        app, api_missions.toggle_mission_definition_api, foreign,
        body={"enabled": False}, guild=GUILD_A)

    assert status == 404
    row = await _definition_row(foreign)
    assert row["enabled"] == 1


@pytest.mark.asyncio
async def test_toggle_own_mission_flips_enabled(app, grant):
    grant()
    own = await _definition(GUILD_A)

    response, status = _call(
        app, api_missions.toggle_mission_definition_api, own,
        body={"enabled": False}, guild=GUILD_A)

    assert status == 200
    assert response.get_json()["success"] is True
    row = await _definition_row(own)
    assert row["enabled"] == 0


@pytest.mark.asyncio
async def test_delete_own_mission_removes_only_that_row(app, grant):
    grant()
    own = await _definition(GUILD_A, name="Mine")
    sibling = await _definition(GUILD_A, name="Sibling")
    foreign = await _definition(GUILD_B, name="Foreign")

    _response, status = _call(
        app, api_missions.delete_mission_definition_api, own, method="DELETE")

    assert status == 200
    assert await _definition_row(own) is None
    assert await _definition_row(sibling) is not None
    assert await _definition_row(foreign) is not None


# ═══════════════════════════════════════════════════════════════════════
# 3. Mass assignment: the body can never choose the guild or the row id
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_create_ignores_body_guild_and_id(app, grant):
    grant()
    body = {
        "name": "Injected", "type": "messages", "target": 3,
        "period": "daily", "reward_type": "coins", "reward_value": "50",
        # Fields the client must not control:
        "guild_id": GUILD_B, "id": 999999, "enabled": 0,
        "created_at": "2000-01-01T00:00:00+00:00",
    }

    response, status = _call(
        app, api_missions.add_mission_definition_api,
        body=body, guild=GUILD_A)

    assert status == 200, response.get_json()
    assert await _definition_count(GUILD_B) == 0
    async with aiosqlite.connect(me.DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, guild_id, name, enabled FROM missions_definitions "
            "WHERE guild_id=? AND name=?", (GUILD_A, "Injected"))
        row = await cur.fetchone()
    assert row is not None
    assert row[0] != 999999          # id is DB-assigned
    assert row[1] == GUILD_A         # session guild, not the body
    assert row[3] == 1               # enabled is not settable from this route


# ═══════════════════════════════════════════════════════════════════════
# 4. Server-side input validation (400 + nothing written)
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("override", [
    {"type": "bogus"},                       # unknown type
    {"period": "hourly"},                    # unknown period
    {"target": 0},                           # non-positive target
    {"target": "many"},                      # non-numeric target
    {"reward_type": "gold"},                 # unknown reward type
    {"reward_value": ""},                    # missing reward value
    {"name": "   "},                          # blank name
    {"name": "x" * (me.MAX_NAME_LENGTH + 1)},  # over-long name
])
@pytest.mark.asyncio
async def test_create_rejects_invalid_payloads(app, grant, override):
    grant()
    body = {"name": "Valid", "type": "messages", "target": 3,
            "period": "daily", "reward_type": "coins",
            "reward_value": "50"}
    body.update(override)

    response, status = _call(
        app, api_missions.add_mission_definition_api, body=body)

    assert status == 400
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["error"]
    assert await _definition_count(GUILD_A) == 0


# ═══════════════════════════════════════════════════════════════════════
# 5. Read isolation on /api/trade/history
# ═══════════════════════════════════════════════════════════════════════
async def _insert_trade(guild_id, user_a, user_b):
    async with aiosqlite.connect(me.DB_PATH) as db:
        await db.execute(
            "INSERT INTO trade_history (guild_id, user_a, user_b, offer_a,"
            " offer_b, created_at) VALUES (?, ?, ?, '{}', '{}', ?)",
            (guild_id, user_a, user_b,
             datetime.now(timezone.utc).isoformat()))
        await db.commit()


@pytest.fixture
def stub_user_cache(monkeypatch):
    import utils.discord_user_cache as user_cache
    monkeypatch.setattr(user_cache, "resolve_users",
                        AsyncMock(return_value={}))


@pytest.mark.asyncio
async def test_trade_history_only_returns_the_session_guild(app, grant,
                                                            stub_user_cache):
    grant()
    await _insert_trade(GUILD_A, 11, 22)
    await _insert_trade(GUILD_B, 33, 44)

    response, status = _call(app, api_trade.api_trade_history, method="GET",
                             guild=GUILD_A)

    assert status == 200
    payload = response.get_json()
    assert len(payload["trades"]) == 1
    assert {payload["trades"][0]["user_a"], payload["trades"][0]["user_b"]} == {
        "11", "22"}
    assert payload["guild_id"] == GUILD_A


@pytest.mark.asyncio
async def test_trade_history_cannot_read_another_guilds_member(app, grant,
                                                               stub_user_cache):
    grant()
    await _insert_trade(GUILD_A, 11, 22)
    await _insert_trade(GUILD_B, OTHER_USER, 22)

    response, status = _call(app, api_trade.api_trade_history, method="GET",
                             guild=GUILD_A, query=f"user_id={OTHER_USER}")

    assert status == 200
    assert response.get_json()["trades"] == []


@pytest.mark.asyncio
async def test_trade_history_rejects_a_malformed_user_id(app, grant,
                                                         stub_user_cache):
    grant()
    response, status = _call(app, api_trade.api_trade_history, method="GET",
                             query="user_id=abc")
    assert status == 400
    assert response.get_json()["success"] is False


# ═══════════════════════════════════════════════════════════════════════
# 6. Toggle payload type (the "false" string must not mean enabled)
# ═══════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("value", ["false", "true", "0", 0, 1, None,
                                    [], {}, ["false"], {"enabled": False}])
@pytest.mark.asyncio
async def test_toggle_rejects_a_non_boolean_enabled(app, grant, value):
    """bool("false") is True — the route used to enable what it was told to
    disable. Only a real JSON boolean may reach the engine."""
    grant()
    mission_id = await _definition(GUILD_A)

    response, status = _call(
        app, api_missions.toggle_mission_definition_api, mission_id,
        body={"enabled": value})

    assert status == 400
    assert response.get_json()["success"] is False
    row = await _definition_row(mission_id)
    assert row["enabled"] == 1          # untouched, in either direction


@pytest.mark.asyncio
async def test_toggle_accepts_both_real_booleans(app, grant):
    grant()
    mission_id = await _definition(GUILD_A)

    _r, off = _call(app, api_missions.toggle_mission_definition_api, mission_id,
                    body={"enabled": False})
    assert off == 200
    assert (await _definition_row(mission_id))["enabled"] == 0

    _r, on = _call(app, api_missions.toggle_mission_definition_api, mission_id,
                   body={"enabled": True})
    assert on == 200
    assert (await _definition_row(mission_id))["enabled"] == 1
